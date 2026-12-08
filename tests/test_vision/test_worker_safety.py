"""Safety regressions for vision workers: frame dedup, ordering, unaveraged witness,
5x5 neighbor ZNCC, _ref_disputed lit-lamp isolation, claim failure, conflict events, and gating.
"""

from __future__ import annotations

import hashlib
import queue
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from katrain.vision.board_state import BLACK, WHITE, BoardStateExtractor
from katrain.vision.camera import FrameMetadata
from katrain.vision.config import DEFAULT_MARGIN_CELLS, BoardConfig
from katrain.vision.config_service import VisionServiceConfig
from katrain.vision.gating import should_detect_moves
from katrain.vision.ipc import CommandType, ConfirmedMove, WorkerCommand, WorkerStatus
from katrain.vision.move_detector import MoveDetector
from katrain.vision.reference_frame import ReferenceFrame, build_sampler, to_gray
from katrain.vision.service import VisionService
from katrain.vision.stone_detector import Detection
from katrain.vision.sync import SyncState, SyncStateMachine
from katrain.vision.worker import ProcessingOverlay, _VisionWorkerLoop
from katrain.vision.worker_inprocess import InProcessAdapter
from tests.test_vision.board_state_corpus import grid_to_px

SIZE = 1056
CONFIG = BoardConfig(margin_cells=DEFAULT_MARGIN_CELLS)


def _cell_centre(row: int, col: int) -> tuple[int, int]:
    x_mm = CONFIG.border_width_mm + col * CONFIG.grid_spacing_w
    y_mm = CONFIG.border_length_mm + row * CONFIG.grid_spacing_l
    return int(round(x_mm / CONFIG.total_width * SIZE)), int(round(y_mm / CONFIG.total_length * SIZE))


def _board_frame(stones=(), seed: int = 0) -> np.ndarray:
    rng = np.random.default_rng(seed)
    frame = np.full((SIZE, SIZE, 3), 150, np.uint8)
    frame[..., 0] = 120
    frame = np.clip(frame.astype(np.int16) + rng.integers(0, 25, frame.shape), 0, 255).astype(np.uint8)
    for i in range(19):
        x, y = _cell_centre(i, i)
        frame[max(0, y - 1) : y + 1, :] = 90
        frame[:, max(0, x - 1) : x + 1] = 90
    yy, xx = np.mgrid[0:SIZE, 0:SIZE]
    for row, col, colour in stones:
        x, y = _cell_centre(row, col)
        frame[(xx - x) ** 2 + (yy - y) ** 2 <= 24**2] = 235 if colour == WHITE else 25
    return frame


def _det(row: int, col: int, cls: int, conf: float = 0.9) -> Detection:
    x, y = grid_to_px(CONFIG, float(col), float(row))
    return Detection(x_center=x, y_center=y, class_id=cls, confidence=conf, bbox=(x - 20, y - 20, x + 20, y + 20))


def _empty() -> np.ndarray:
    return np.zeros((19, 19), dtype=int)


class _DuplicateMetadataCamera:
    is_connected = True

    def __init__(self, entries):
        self._entries = list(entries)
        self.worker = None

    def is_frame_metadata_current(self, metadata):
        return metadata.stream_generation == 1

    def read_frame_with_metadata(self):
        frame, stream_gen, seq, ts = self._entries.pop(0)
        if not self._entries:
            self.worker._running = False
        meta = FrameMetadata(stream_gen, seq, ts, 1, 1, True, 0.0, True)
        return frame, meta


class _DuplicateIdentifiedCamera:
    is_connected = True

    def __init__(self, entries):
        self._entries = list(entries)
        self.worker = None

    def read_frame_identified(self):
        frame, seq, ts = self._entries.pop(0)
        if not self._entries:
            self.worker._running = False
        return frame, seq, ts


def _make_inprocess(camera, *, ref_mode="off", averager_n=1, consistency_frames=3):
    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        worker = InProcessAdapter(
            {
                "board_size": 19,
                "enhance": "off",
                "auto_exposure": "off",
                "capture_fps": 100000,
                "reference_check": ref_mode,
                "frame_average": averager_n,
                "move_confirm_frames": consistency_frames,
                "move_confirm_fast_frames": consistency_frames,
            },
            camera=camera,
            lighting_disabled=True,
        )
    camera.worker = worker
    worker.needs_frames = lambda: True
    worker._geometry = SimpleNamespace(points=None)
    worker._active_extractor = lambda: BoardStateExtractor(CONFIG)
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._maybe_send_preview = MagicMock()
    worker._bound = True
    worker._binding_epoch = 1
    worker._expected_revision = 1
    worker._expected_np = _empty()
    worker._sync.bind()
    worker._sync.confirm_pose_lock()
    worker._sync.set_expected_board(_empty(), expected_node_id=10)
    worker._move_detector.force_sync(_empty())
    return worker


def _make_subprocess(camera, *, consistency_frames=3):
    w = _VisionWorkerLoop(
        queue.Queue(),
        queue.Queue(),
        queue.Queue(),
        queue.Queue(),
        {
            "auto_exposure": "off",
            "enhance": "off",
            "frame_average": 1,
            "move_confirm_frames": consistency_frames,
            "move_confirm_fast_frames": consistency_frames,
        },
    )
    w._camera = camera
    camera.worker = w
    w._overlay = ProcessingOverlay()
    w._overlay_lock = threading.Lock()
    w._detector = MagicMock()
    w._detector.detect.return_value = []
    w._board_finder = MagicMock()
    w._board_finder.pre_corner_point = [(0, 0), (10, 0), (10, 10), (0, 10)]
    w._board_finder.last_transform_matrix = None
    w._add_threshold = 0.5
    w._enhance_mode = "off"
    w._motion_is_stable = MagicMock(return_value=True)
    w._maybe_publish_status = MagicMock()
    w._state_extractor = BoardStateExtractor(CONFIG)
    w._bound = True
    w._binding_epoch = 1
    w._expected_revision = 1
    w._expected_np = _empty()
    w._sync.bind()
    w._sync.confirm_pose_lock()
    w._sync.set_expected_board(_empty(), expected_node_id=10)
    w._move_detector.force_sync(_empty())
    return w


def _events(worker) -> list:
    out = []
    while (evt := worker.get_event() if hasattr(worker, "get_event") else _pop_q(worker._event_queue)) is not None:
        out.append(evt)
    return out


def _pop_q(q):
    try:
        return q.get_nowait()
    except queue.Empty:
        return None


def test_duplicate_camera_seq_does_not_advance_voting_or_confirm_in_bound_mode():
    frame = _board_frame([(3, 3, BLACK)])
    camera_inproc = _DuplicateMetadataCamera([(frame, 1, 42, float(i + 1)) for i in range(5)])
    worker = _make_inprocess(camera_inproc)
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = [_det(3, 3, 0)]
    worker._running = True
    worker._loop()

    assert worker._observation_seq == 1
    assert not any(isinstance(e, ConfirmedMove) for e in _events(worker))
    assert worker._detector.detect.call_count == 1

    camera_sub = _DuplicateIdentifiedCamera([(frame, 42, float(i + 1)) for i in range(5)])
    sub = _make_subprocess(camera_sub)
    sub._board_finder.find_focus.return_value = (frame, True)
    sub._detector.detect.return_value = [_det(3, 3, 0)]
    sub._running = True
    sub._processing_loop()

    assert sub._observation_seq == 1
    assert not any(isinstance(e, ConfirmedMove) for e in _events(sub))
    assert sub._detector.detect.call_count == 1


def test_lit_lamp_period_does_not_consume_conflict_attempt_or_mark_ref_disputed():
    empty_frame = _board_frame()
    stone_frame = _board_frame([(9, 9, BLACK)])
    frames = [empty_frame, empty_frame] + [stone_frame] * 16

    class _LightOwner:
        def __init__(self):
            self.all_dark = True

        def reference_lighting_snapshot(self):
            return SimpleNamespace(
                request_revision=1,
                shown_revision=1,
                connection_generation=1,
                all_dark=self.all_dark,
                shown_at=0.0,
                available=True,
            )

        def try_commit_reference_lighting(self, token, local_commit):
            if not self.all_dark:
                return False
            local_commit()
            return True

    light = _LightOwner()

    class _Cam:
        is_connected = True

        def __init__(self):
            self.worker = None
            self.idx = 0

        def is_frame_metadata_current(self, metadata):
            return metadata.stream_generation == 1

        def read_frame_with_metadata(self):
            self.idx += 1
            if self.idx == 3:
                light.all_dark = False
                self.worker._cmd_queue.put(WorkerCommand(CommandType.SET_LIT_POINTS, {"points": [[3, 3]]}))
            elif self.idx == 13:
                light.all_dark = True
                self.worker._cmd_queue.put(WorkerCommand(CommandType.SET_LIT_POINTS, {"points": []}))
            img = frames[self.idx - 1]
            if self.idx >= len(frames):
                self.worker._running = False
            return img, FrameMetadata(1, self.idx, float(self.idx + 1), 1, 1, True, 0.0, True)

    cam = _Cam()
    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        worker = InProcessAdapter(
            {
                "board_size": 19,
                "enhance": "off",
                "auto_exposure": "off",
                "capture_fps": 100000,
                "reference_check": "on",
                "frame_average": 1,
                "move_confirm_frames": 3,
                "move_confirm_fast_frames": 3,
            },
            camera=cam,
            lighting_owner=light,
            lighting_disabled=False,
        )
    cam.worker = worker
    worker.needs_frames = lambda: True
    worker._geometry = SimpleNamespace(points=None)
    worker._active_extractor = lambda: BoardStateExtractor(CONFIG)
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._maybe_send_preview = MagicMock()
    worker._warp_frame = lambda img: (img, True)

    def detect(image):
        x, y = _cell_centre(9, 9)
        return [_det(9, 9, 0)] if image[y, x, 0] < 60 else []

    worker._detector.detect.side_effect = detect
    empty = _empty()
    digest = hashlib.sha256(np.asarray(empty, dtype=np.int8, order="C").tobytes()).hexdigest()
    worker.send_command(
        WorkerCommand(
            CommandType.BIND,
            {
                "binding_epoch": 1,
                "source_nonce": "src",
                "worker_generation": "wg",
                "reference_candidate_enabled": True,
            },
        )
    )
    worker.send_command(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {
                "board": empty.tolist(),
                "binding_epoch": 1,
                "expected_revision": 1,
                "expected_node_id": 10,
                "source_nonce": "src",
                "worker_generation": "wg",
                "board_digest": digest,
            },
        )
    )
    worker._drain_commands()
    worker._sync.confirm_pose_lock()

    # Keep refcheck holding (9, 9) during lit frames by simulating unchanged reference ZNCC
    # even though stone_frame arrived, then clearing lit lamp on frame 13.
    orig_unchanged = ReferenceFrame.unchanged
    call_idx = [0]

    def scripted_unchanged(self, gray, threshold):
        mask, sim = orig_unchanged(self, gray, threshold)
        call_idx[0] += 1
        if 3 <= call_idx[0] <= 12:
            mask[9, 9] = True
            sim[9, 9] = 0.99
        return mask, sim

    with patch.object(ReferenceFrame, "unchanged", scripted_unchanged):
        worker._running = True
        worker._loop()

    assert not worker._ref_disputed[9, 9]
    assert (9, 9) not in worker._reference_conflict_attempted
    confirmed = [e for e in _events(worker) if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (9, 9, BLACK)


def test_empty_center_placement_with_5x5_neighbor_zncc_anomalies_confirms_cleanly():
    ref_frame = _board_frame()
    hover_frame = _board_frame([(9, 9, BLACK)])
    entries = [(hover_frame, 1, i + 1, float(i + 2)) for i in range(4)]
    cam = _DuplicateMetadataCamera(entries)
    worker = _make_inprocess(cam, ref_mode="on", averager_n=1, consistency_frames=3)
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = [_det(9, 9, 0, conf=0.92)]

    sampler = build_sampler(SIZE, SIZE, CONFIG)
    worker._ref_sampler = sampler
    worker._reference = ReferenceFrame(sampler, to_gray(ref_frame), _empty())
    worker._reference_target = worker._reference_position = None
    meta = FrameMetadata(1, 1, 1.0, 1, 1, True, 0.0, True)
    worker._reference_origin = (meta, None, worker._geometry)
    worker._reference_live = lambda: True

    orig_unchanged = ReferenceFrame.unchanged

    def hover_unchanged(self, gray, threshold):
        mask, sim = orig_unchanged(self, gray, threshold)
        sim[8, 8] = 0.40
        sim[8, 9] = 0.35
        mask[8, 8] = False
        mask[8, 9] = False
        return mask, sim

    with patch.object(ReferenceFrame, "unchanged", hover_unchanged):
        worker._running = True
        worker._loop()

    evts = _events(worker)
    assert not any(
        isinstance(e, dict) and e.get("type") == "ambiguous_stone" and e["data"].get("reason") == "neighborhood_changed"
        for e in evts
    )
    confirmed = [e for e in evts if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (9, 9, BLACK)


def test_unaveraged_single_frame_witness_blocks_averager_ghost_after_hand_leaves():
    from katrain.vision.temporal import FrameAverager

    stone_img = _board_frame([(5, 5, BLACK)])
    empty_img = _board_frame()
    entries = [(stone_img, 1, i + 1, float(i + 2)) for i in range(2)] + [
        (empty_img, 1, 3, 4.0),
    ]
    cam = _DuplicateMetadataCamera(entries)
    worker = _make_inprocess(cam, ref_mode="off", averager_n=8, consistency_frames=3)
    worker._warp_frame = lambda img: (img, True)

    # Averaged frame still has dark residual at (5,5) on frame 3, whereas raw unaveraged frame is empty!
    # Use conf=0.92 (>= 0.85) to prove witness runs unconditionally whenever multi-frame averaging is active.
    x, y = _cell_centre(5, 5)

    def detect(image):
        return [_det(5, 5, 0, conf=0.92)] if float(image[y - 10 : y + 10, x - 10 : x + 10, 0].mean()) < 110 else []

    worker._detector.detect.side_effect = detect
    worker._running = True
    worker._loop()

    evts = _events(worker)
    assert not any(isinstance(e, ConfirmedMove) for e in evts)

    sub_cam = _DuplicateIdentifiedCamera([(stone_img, i + 1, float(i + 2)) for i in range(2)] + [(empty_img, 3, 4.0)])
    sub = _make_subprocess(sub_cam, consistency_frames=3)
    sub._averager = FrameAverager(8)
    sub._board_finder.find_focus.side_effect = lambda frame, **_kw: (frame, True)
    sub._detector.detect.side_effect = detect
    sub._running = True
    sub._processing_loop()

    assert not any(isinstance(e, ConfirmedMove) for e in _events(sub))


def test_claim_confirmed_move_failure_prevents_emit_and_force_sync():
    frame = _board_frame([(3, 3, BLACK)])

    # InProcessAdapter
    cam1 = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(3)])
    w1 = _make_inprocess(cam1, consistency_frames=3)
    w1._warp_frame = lambda img: (img, True)
    w1._detector.detect.return_value = [_det(3, 3, 0, conf=0.92)]
    w1._sync.claim_confirmed_move = MagicMock(return_value=False)
    orig_force_sync_1 = w1._move_detector.force_sync
    w1._move_detector.force_sync = MagicMock(side_effect=orig_force_sync_1)
    w1._running = True
    w1._loop()

    assert w1._sync.claim_confirmed_move.called
    assert not any(isinstance(e, ConfirmedMove) for e in _events(w1))
    w1._move_detector.force_sync.assert_not_called()

    # _VisionWorkerLoop (subprocess worker)
    cam2 = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(3)])
    w2 = _make_subprocess(cam2, consistency_frames=3)
    w2._board_finder.find_focus.return_value = (frame, True)
    w2._detector.detect.return_value = [_det(3, 3, 0, conf=0.92)]
    w2._sync.claim_confirmed_move = MagicMock(return_value=False)
    orig_force_sync_2 = w2._move_detector.force_sync
    w2._move_detector.force_sync = MagicMock(side_effect=orig_force_sync_2)
    w2._running = True
    w2._processing_loop()

    assert w2._sync.claim_confirmed_move.called
    assert not any(isinstance(e, ConfirmedMove) for e in _events(w2))
    w2._move_detector.force_sync.assert_not_called()


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_set_expected_board_node_change_on_identical_board_clears_candidates(kind):
    board = _empty()
    if kind == "inprocess":
        with patch("katrain.vision.worker_inprocess.StoneDetector"):
            w = InProcessAdapter({"board_size": 19}, camera=None)
        drain = w._drain_commands
    else:
        w = _VisionWorkerLoop.__new__(_VisionWorkerLoop)
        w._cmd_queue = queue.Queue()
        w._running = True
        w._sync = SyncStateMachine()
        w._move_detector = MoveDetector(consistency_frames=3)
        from katrain.vision.move_detector import PendingConfidencePeak

        w._conf_peak = PendingConfidencePeak()
        w._expected_np = None
        w._expected_node_id = None
        w._expected_color = None
        w._expected_revision = 0
        w._binding_epoch = 0
        w._active_conflict_id = None
        w._active_conflict_candidates = ()
        drain = w._process_commands

    w._cmd_queue.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {"board": board.tolist(), "expected_node_id": 10, "expected_player": "B"},
        )
    )
    drain()
    cand_board = board.copy()
    cand_board[4, 4] = BLACK
    w._move_detector.detect_new_move(cand_board, expected_color=BLACK)
    assert w._move_detector.pending_move == (4, 4, BLACK)

    # Pass move: board matrix is identical, expected_node_id changes 10 -> 11
    w._cmd_queue.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {"board": board.tolist(), "expected_node_id": 11, "expected_player": "W"},
        )
    )
    drain()
    assert w._move_detector.pending_move is None
    assert w._expected_node_id == 11
    assert w._expected_color == WHITE


def test_persistent_competition_emits_move_conflict_with_node_and_epoch_metadata():
    frame = _board_frame([(3, 3, BLACK), (15, 15, BLACK)])
    cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(4)])
    w = _make_inprocess(cam, consistency_frames=3)
    w._expected_color = BLACK
    w._expected_node_id = 42
    w._binding_epoch = 7
    w._expected_revision = 9
    w._warp_frame = lambda img: (img, True)
    w._detector.detect.return_value = [_det(3, 3, 0, conf=0.9), _det(15, 15, 0, conf=0.9)]
    w._running = True
    w._loop()

    evts = _events(w)
    assert not any(isinstance(e, ConfirmedMove) for e in evts)
    conflicts = [e for e in evts if isinstance(e, dict) and e.get("type") == "move_conflict"]
    assert len(conflicts) == 1
    data = conflicts[0]["data"]
    assert data["conflict_id"]
    assert data["candidates"] == [[3, 3, BLACK], [15, 15, BLACK]]
    assert data["color"] == BLACK
    assert data["expected_node_id"] == 42
    assert data["binding_epoch"] == 7
    assert data["expected_revision"] == 9
    assert data["observation_seq"] == 3
    status = w.get_status()
    assert status.conflict_id == data["conflict_id"]
    assert status.conflict_candidates == [[3, 3, BLACK], [15, 15, BLACK]]

    w.send_command(WorkerCommand(CommandType.RESAMPLE_CONFLICT))
    w._drain_commands()
    assert w._move_detector.pending_move is None
    assert w._active_conflict_id is None


def test_gating_blocks_bound_detection_when_sync_state_is_board_lost_or_degraded():
    assert not should_detect_moves(True, False, False, False, "board_lost")
    assert not should_detect_moves(True, False, False, False, "degraded")
    assert not should_detect_moves(True, False, False, False, "calibrating")
    assert not should_detect_moves(True, False, False, False, "setup_in_progress")
    assert should_detect_moves(True, False, False, False, "synced")
    assert should_detect_moves(True, False, False, False, "mismatch_warning")
    assert should_detect_moves(True, False, False, False, "capture_pending")


def test_vision_service_observation_details_expected_player_and_resample_conflict():
    svc = VisionService(VisionServiceConfig())
    worker = MagicMock()
    svc._worker = worker
    svc._binding_epoch = 3
    svc._expected_revision = 5
    worker.get_status.return_value = WorkerStatus(
        detected_board=_empty().tolist(),
        observation_seq=12,
        camera_stream_generation=2,
        camera_frame_seq=99,
        camera_frame_ts=123.4,
        frame_usable=True,
        expected_node_id=88,
        sync_state="synced",
    )
    details = svc.get_board_observation_details()
    assert details == {
        "board": _empty().tolist(),
        "observation_seq": 12,
        "camera_stream_generation": 2,
        "camera_frame_seq": 99,
        "camera_frame_ts": 123.4,
        "frame_usable": True,
        "frame_unusable_reason": "",
        "binding_epoch": 3,
        "expected_revision": 5,
        "expected_node_id": 88,
        "sync_state": "synced",
        "conflict_id": None,
    }

    session = SimpleNamespace(katrain=SimpleNamespace(game=object()))
    svc.bind_session("s", session=session)
    source = svc.capture_binding_source("s", session)
    svc.publish_expected_from_stones(source, [], expected_node_id=10, expected_player="W")
    cmd = worker.send_command.call_args.args[0]
    assert cmd.action == CommandType.SET_EXPECTED_BOARD
    assert cmd.data["expected_player"] == "W"

    svc.resample_conflict()
    assert worker.send_command.call_args.args[0].action == CommandType.RESAMPLE_CONFLICT


def test_large_capture_exemption_prevents_false_board_lost_in_worker_loop():
    expected = _empty()
    # Build a 10-stone White group along row 1 cols 0..9 with only liberty (0, 0)
    # Wait: put White at (0, 1)..(0, 10) (10 stones), surrounded by Black at (1, 1)..(1, 10) and (0, 11),
    # leaving (0, 0) as the sole liberty!
    for c in range(1, 11):
        expected[0, c] = WHITE
        expected[1, c] = BLACK
    expected[0, 11] = BLACK
    expected[1, 0] = BLACK

    frame = _board_frame(
        [(0, 0, BLACK)] + [(r, c, int(expected[r, c])) for r in range(19) for c in range(19) if expected[r, c]]
    )
    cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(3)])
    w = _make_inprocess(cam, consistency_frames=3)
    w._expected_np = expected.copy()
    w._sync.reset(expected)
    w._sync.set_expected_board(expected, expected_node_id=20)
    w._move_detector.force_sync(expected)
    w._warp_frame = lambda img: (img, True)
    dets = [_det(0, 0, 0, conf=0.92)]
    for r in range(19):
        for c in range(19):
            if expected[r, c] == BLACK:
                dets.append(_det(r, c, 0, conf=0.92))
    w._detector.detect.return_value = dets
    w._running = True
    w._loop()

    evts = _events(w)
    assert w._sync.state != SyncState.BOARD_LOST
    assert not any(isinstance(e, dict) and e.get("type") == "board_lost" for e in evts)
    confirmed = [e for e in evts if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (0, 0, BLACK)


@pytest.mark.parametrize("offset_cells", [0.31, 0.36, 0.42])
def test_normal_off_center_stone_snaps_and_confirms_without_off_grid_diversion(offset_cells):
    frame = _board_frame([(9, 9, BLACK)])
    x, y = grid_to_px(CONFIG, 9.0 + offset_cells, 9.0)
    det = Detection(x_center=x, y_center=y, class_id=0, confidence=0.92, bbox=(x - 20, y - 20, x + 20, y + 20))

    cam1 = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(3)])
    w1 = _make_inprocess(cam1, consistency_frames=3)
    w1._warp_frame = lambda img: (img, True)
    w1._detector.detect.return_value = [det]
    w1._running = True
    w1._loop()

    evts1 = _events(w1)
    assert not any(
        isinstance(e, dict) and e.get("type") == "ambiguous_stone" and e["data"].get("reason") == "off_grid"
        for e in evts1
    )
    confirmed1 = [e for e in evts1 if isinstance(e, ConfirmedMove)]
    assert len(confirmed1) == 1
    assert (confirmed1[0].row, confirmed1[0].col, confirmed1[0].color) == (9, 9, BLACK)

    cam2 = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(3)])
    w2 = _make_subprocess(cam2, consistency_frames=3)
    w2._board_finder.find_focus.return_value = (frame, True)
    w2._detector.detect.return_value = [det]
    w2._running = True
    w2._processing_loop()

    evts2 = _events(w2)
    assert not any(
        isinstance(e, dict) and e.get("type") == "ambiguous_stone" and e["data"].get("reason") == "off_grid"
        for e in evts2
    )
    confirmed2 = [e for e in evts2 if isinstance(e, ConfirmedMove)]
    assert len(confirmed2) == 1
    assert (confirmed2[0].row, confirmed2[0].col, confirmed2[0].color) == (9, 9, BLACK)


def test_diag_ring_records_last_10_frames():
    frame = _board_frame()
    cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(12)])
    w = _make_inprocess(cam, consistency_frames=3)
    w._warp_frame = lambda img: (img, True)
    w._detector.detect.return_value = []
    w._running = True
    w._loop()

    assert len(w._diag_ring) == 10
    assert w._diag_ring[-1]["observation_seq"] == 12
    assert w._diag_ring[-1]["frame_seq"] == 12
    assert w._diag_ring[-1]["stream_generation"] == 1
    assert w._diag_ring[-1]["exposure_ok"] is True
    assert w._diag_ring[-1]["motion_still"] is True


def test_duplicate_camera_seq_preserves_detected_board_and_frame_usable():
    frame = _board_frame([(3, 3, BLACK)])
    camera_inproc = _DuplicateMetadataCamera([(frame, 1, 42, float(i + 1)) for i in range(4)])
    worker = _make_inprocess(camera_inproc)
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = [_det(3, 3, 0)]
    worker._running = True
    worker._loop()

    status = worker.get_status()
    assert status is not None
    assert status.frame_usable is True
    assert status.detected_board is not None
    assert status.detected_board[3][3] == BLACK

    class _SubDupCam(_DuplicateIdentifiedCamera):
        def read_frame_identified(self):
            if len(self._entries) < 4 and self.worker is not None:
                self.worker._last_status_time = 0.0
            return super().read_frame_identified()

    camera_sub = _SubDupCam([(frame, 42, float(i + 1)) for i in range(4)])
    sub = _make_subprocess(camera_sub)
    sub._maybe_publish_status = _VisionWorkerLoop._maybe_publish_status.__get__(sub, _VisionWorkerLoop)
    sub._board_finder.find_focus.return_value = (frame, True)
    sub._detector.detect.return_value = [_det(3, 3, 0)]
    sub._running = True
    sub._processing_loop()

    assert sub._frame_usable is True
    sub_status = _pop_q(sub._status_queue)
    assert sub_status is not None
    assert sub_status.frame_usable is True
    assert sub_status.detected_board is not None
    assert sub_status.detected_board[3][3] == BLACK


def test_stale_reference_after_capture_does_not_false_trigger_neighborhood_changed():
    ref_board = _empty()
    ref_board[8, 8] = WHITE
    ref_board[8, 9] = WHITE
    ref_frame = _board_frame([(8, 8, WHITE), (8, 9, WHITE)])
    play_frame = _board_frame([(9, 9, BLACK)])
    cam = _DuplicateMetadataCamera([(play_frame, 1, i + 1, float(i + 2)) for i in range(3)])
    worker = _make_inprocess(cam, ref_mode="on", averager_n=1, consistency_frames=3)
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = [_det(9, 9, 0, conf=0.92)]

    sampler = build_sampler(SIZE, SIZE, CONFIG)
    worker._ref_sampler = sampler
    worker._reference = ReferenceFrame(sampler, to_gray(ref_frame), ref_board)
    worker._ref_stale = True
    worker._reference_target = worker._reference_position = None
    meta = FrameMetadata(1, 1, 1.0, 1, 1, True, 0.0, True)
    worker._reference_origin = (meta, None, worker._geometry)
    worker._reference_live = lambda: True

    orig_unchanged = ReferenceFrame.unchanged

    def capture_unchanged(self, gray, threshold):
        mask, sim = orig_unchanged(self, gray, threshold)
        sim[8, 8] = 0.40
        sim[8, 9] = 0.35
        mask[8, 8] = False
        mask[8, 9] = False
        return mask, sim

    with patch.object(ReferenceFrame, "unchanged", capture_unchanged):
        worker._running = True
        worker._loop()

    evts = _events(worker)
    assert not any(
        isinstance(e, dict) and e.get("type") == "ambiguous_stone" and e["data"].get("reason") == "neighborhood_changed"
        for e in evts
    )
    confirmed = [e for e in evts if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (9, 9, BLACK)


def test_vision_service_resets_published_expected_player_on_none_and_resends_same_player():
    svc = VisionService(VisionServiceConfig())
    worker = MagicMock()
    svc._worker = worker
    session = SimpleNamespace(katrain=SimpleNamespace(game=object()))
    svc.bind_session("s", session=session)
    source = svc.capture_binding_source("s", session)

    assert svc.publish_expected_from_stones(source, [], expected_node_id=10, expected_player="W")
    move = ConfirmedMove(3, 3, BLACK, 1, source.binding_epoch, svc.expected_revision)
    baseline = svc.capture_reference_baseline(source, move)
    assert baseline is not None

    board_after = _empty()
    board_after[3, 3] = BLACK
    assert svc.publish_accepted_reference(source, move, baseline, 11, 10, board_after)
    assert svc._published_expected_player is None

    worker.send_command.reset_mock()
    # Same board and same node_id=11, now explicitly publishing expected_player="W" again
    svc.publish_expected_from_stones(source, [["B", [3, 15]]], expected_node_id=11, expected_player="W")
    set_cmds = [
        call.args[0]
        for call in worker.send_command.call_args_list
        if call.args[0].action == CommandType.SET_EXPECTED_BOARD
    ]
    assert len(set_cmds) == 1
    assert set_cmds[0].data["expected_player"] == "W"

    # Also verify complete_local_window clears _published_expected_player so re-sending "W" works
    import time

    worker.supports_local_confirmation = True
    assert svc.set_local_confirmation_mode(True, session_id="s", game_id=None)
    worker.get_status.return_value = WorkerStatus(
        local_confirmation_session_id="s",
        local_confirmation_game_id=None,
        local_confirmation_mode_generation=svc._local_mode_generation,
        local_confirmation_ready=True,
    )
    assert svc.open_local_window(
        "tok-1",
        board_after,
        expected_node_id=11,
        expected_color=WHITE,
        deadline_monotonic=time.monotonic() + 10.0,
    )
    board_local = board_after.copy()
    board_local[4, 4] = WHITE
    assert svc.complete_local_window("tok-1", board_local, expected_node_id=12)
    assert svc._published_expected_player is None
    worker.send_command.reset_mock()
    svc.publish_expected_from_stones(source, [["B", [3, 15]], ["W", [4, 14]]], expected_node_id=12, expected_player="W")
    set_cmds_local = [
        call.args[0]
        for call in worker.send_command.call_args_list
        if call.args[0].action == CommandType.SET_EXPECTED_BOARD
    ]
    assert len(set_cmds_local) == 1
    assert set_cmds_local[0].data["expected_player"] == "W"


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_command_handlers_reset_conflict_expected_and_conf_maps(kind):
    if kind == "inprocess":
        with patch("katrain.vision.worker_inprocess.StoneDetector"):
            w = InProcessAdapter({"board_size": 19}, camera=None)
        drain = w._drain_commands
    else:
        w = _VisionWorkerLoop(queue.Queue(), queue.Queue(), queue.Queue(), queue.Queue(), {})
        w._board_finder = MagicMock()
        drain = w._process_commands

    board = _empty()
    # 1) expected_player-only change on identical board/node/revision clears candidates, peak, and conflict
    w._cmd_queue.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {"board": board.tolist(), "expected_node_id": 10, "expected_player": "B"},
        )
    )
    drain()
    cand_board = board.copy()
    cand_board[4, 4] = BLACK
    w._move_detector.detect_new_move(cand_board, expected_color=BLACK)
    w._conf_peak.observe((4, 4, BLACK), {(4, 4, BLACK): 0.85})
    w._active_conflict_id = "cid-1"
    w._active_conflict_candidates = ((4, 4, BLACK), (5, 5, BLACK))

    w._cmd_queue.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {"board": board.tolist(), "expected_node_id": 10, "expected_player": "W"},
        )
    )
    drain()
    assert w._expected_color == WHITE
    assert w._move_detector.pending_move is None
    assert w._conf_peak.peak_for((4, 4, BLACK)) is None
    assert w._active_conflict_id is None
    assert w._active_conflict_candidates == ()

    # 2) RESET_SYNC clears conflict state and both conf maps
    w._active_conflict_id = "cid-2"
    w._active_conflict_candidates = ((3, 3, BLACK), (4, 4, BLACK))
    w._prev_conf_map = {(3, 3): 0.8}
    w._prev_color_conf_map = {(3, 3, BLACK): 0.8}
    w._cmd_queue.put(WorkerCommand(CommandType.RESET_SYNC))
    drain()
    assert w._active_conflict_id is None
    assert w._active_conflict_candidates == ()
    assert w._prev_conf_map == {}
    assert w._prev_color_conf_map == {}

    # 3) BIND resets _expected_node_id, _expected_color, and active conflict state
    w._expected_node_id = 99
    w._expected_color = WHITE
    w._active_conflict_id = "cid-3"
    w._active_conflict_candidates = ((2, 2, WHITE), (3, 3, WHITE))
    w._cmd_queue.put(WorkerCommand(CommandType.BIND, {"binding_epoch": 5}))
    drain()
    assert w._expected_node_id is None
    assert w._expected_color is None
    assert w._active_conflict_id is None
    assert w._active_conflict_candidates == ()

    # 4) SET_GAME_OVER(ended=True) clears conflict state and both conf maps
    w._active_conflict_id = "cid-4"
    w._active_conflict_candidates = ((1, 1, BLACK), (2, 2, BLACK))
    w._prev_conf_map = {(1, 1): 0.7}
    w._prev_color_conf_map = {(1, 1, BLACK): 0.7}
    w._cmd_queue.put(WorkerCommand(CommandType.SET_GAME_OVER, {"ended": True, "binding_epoch": 5}))
    drain()
    assert w._active_conflict_id is None
    assert w._active_conflict_candidates == ()
    assert w._prev_conf_map == {}
    assert w._prev_color_conf_map == {}


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_workers_confirm_valid_move_when_unrelated_expected_stone_missing(kind, caplog):
    expected = _empty()
    expected[2, 14] = WHITE
    expected[3, 9] = WHITE
    expected[9, 2] = BLACK

    # Unrelated expected stone (9,2)B is briefly occluded while valid stone (2,16)B at conf=0.90 settles.
    stones = [(2, 14, WHITE), (3, 9, WHITE), (2, 16, BLACK)]
    frame = _board_frame(stones)
    dets = [_det(r, c, 0 if clr == BLACK else 1, conf=0.90) for r, c, clr in stones]

    if kind == "inprocess":
        cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(5)])
        w = _make_inprocess(cam, consistency_frames=3)
        w._warp_frame = lambda img: (img, True)
        run_loop = w._loop
    else:
        cam = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(5)])
        w = _make_subprocess(cam, consistency_frames=3)
        w._board_finder.find_focus.side_effect = lambda img, **_kw: (img, True)
        run_loop = w._processing_loop

    w._expected_np = expected.copy()
    w._expected_color = BLACK
    w._sync.reset(expected)
    w._sync.set_expected_board(expected, expected_node_id=20)
    w._move_detector.force_sync(expected)
    w._detector.detect.return_value = dets
    w._running = True
    with caplog.at_level("INFO"):
        run_loop()

    evts = _events(w)
    confirmed = [e for e in evts if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (2, 16, BLACK)
    assert "deferring confirm" not in caplog.text


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
@pytest.mark.parametrize("conf,expect_confirmed", [(0.63, False), (0.66, True)])
def test_workers_default_065_ambiguous_gate_diverts_063_and_confirms_066(kind, conf, expect_confirmed):
    frame = _board_frame([(6, 1, BLACK)])
    dets = [_det(6, 1, 0, conf=conf)]

    if kind == "inprocess":
        cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(6)])
        w = _make_inprocess(cam, consistency_frames=3)
        w._warp_frame = lambda img: (img, True)
        run_loop = w._loop
    else:
        cam = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(6)])
        w = _make_subprocess(cam, consistency_frames=3)
        w._board_finder.find_focus.return_value = (frame, True)
        run_loop = w._processing_loop

    assert w._ambiguous_confidence == pytest.approx(0.65)
    w._expected_color = BLACK
    w._detector.detect.return_value = dets
    w._running = True
    run_loop()

    evts = _events(w)
    confirmed = [e for e in evts if isinstance(e, ConfirmedMove)]
    ambigs = [e for e in evts if isinstance(e, dict) and e.get("type") == "ambiguous_stone"]
    if expect_confirmed:
        assert len(confirmed) == 1
        assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (6, 1, BLACK)
        assert ambigs == []
    else:
        assert confirmed == []
        assert len(ambigs) == 1
        assert ambigs[0]["data"]["reason"] == "low_confidence"


def test_workers_scope_pending_and_fast_peak_by_expected_color():
    # Opposite-color WHITE at (4,4) with high conf 0.90 sits in _candidates with count=2;
    # Expected-color BLACK at (2,16) has conf 0.60 (< 0.70 fast gate).
    # Must NOT use WHITE's 0.90 peak to grant fast path (3 frames) to BLACK (consistency_frames=5).
    frame = _board_frame([(4, 4, WHITE), (2, 16, BLACK)])
    dets = [_det(4, 4, 1, conf=0.90), _det(2, 16, 0, conf=0.60)]

    def setup_candidates(worker):
        worker._expected_color = BLACK
        worker._fast_confirm_frames = 3
        worker._fast_confirm_confidence = 0.70
        worker._ambiguous_confidence = 0.42
        b = _empty()
        b[4, 4] = WHITE
        worker._move_detector.detect_new_move(b)
        worker._move_detector.detect_new_move(b)
        worker._conf_peak.observe((4, 4, WHITE), {(4, 4, WHITE): 0.90})

    # InProcessAdapter: 4 frames (frame 1 sets prev_observed, frames 2-4 give BLACK count=3) -> must NOT fast-confirm
    cam1 = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(4)])
    w1 = _make_inprocess(cam1, consistency_frames=5)
    setup_candidates(w1)
    w1._warp_frame = lambda img: (img, True)
    w1._detector.detect.return_value = dets
    w1._running = True
    w1._loop()

    evts1 = _events(w1)
    assert not any(isinstance(e, ConfirmedMove) for e in evts1)
    pend1 = [e for e in evts1 if isinstance(e, dict) and e.get("type") == "move_pending"]
    assert pend1 and pend1[0]["data"] == {"row": 2, "col": 16, "color": BLACK}

    # _VisionWorkerLoop
    cam2 = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(4)])
    w2 = _make_subprocess(cam2, consistency_frames=5)
    setup_candidates(w2)
    w2._board_finder.find_focus.return_value = (frame, True)
    w2._detector.detect.return_value = dets
    w2._running = True
    w2._processing_loop()

    evts2 = _events(w2)
    assert not any(isinstance(e, ConfirmedMove) for e in evts2)
    pend2 = [e for e in evts2 if isinstance(e, dict) and e.get("type") == "move_pending"]
    assert pend2 and pend2[0]["data"] == {"row": 2, "col": 16, "color": BLACK}


def test_ambiguous_non_low_confidence_log_does_not_claim_peak_lt_gate(caplog):
    expected = _empty()
    expected[9, 9] = BLACK
    frame = _board_frame([(9, 9, BLACK), (9, 10, BLACK)])
    x, y = grid_to_px(CONFIG, 9.32, 9.0)
    base_det = _det(9, 9, 0, conf=0.95)
    spilled_det = Detection(x_center=x, y_center=y, class_id=0, confidence=0.92, bbox=(x - 20, y - 20, x + 20, y + 20))

    cam1 = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(3)])
    w1 = _make_inprocess(cam1, consistency_frames=3)
    w1._expected_np = expected.copy()
    w1._sync.reset(expected)
    w1._sync.set_expected_board(expected, expected_node_id=10)
    w1._move_detector.force_sync(expected)
    w1._warp_frame = lambda img: (img, True)
    w1._detector.detect.return_value = [base_det, spilled_det]
    w1._running = True
    with caplog.at_level("INFO"):
        w1._loop()
    assert "0.92 < 0.55" not in caplog.text
    assert "reason=spilled" in caplog.text

    caplog.clear()
    cam2 = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(3)])
    w2 = _make_subprocess(cam2, consistency_frames=3)
    w2._expected_np = expected.copy()
    w2._sync.reset(expected)
    w2._sync.set_expected_board(expected, expected_node_id=10)
    w2._move_detector.force_sync(expected)
    w2._board_finder.find_focus.return_value = (frame, True)
    w2._detector.detect.return_value = [base_det, spilled_det]
    w2._running = True
    with caplog.at_level("INFO"):
        w2._processing_loop()
    assert "0.92 < 0.55" not in caplog.text
    assert "reason=spilled" in caplog.text


def test_promoter_pauses_in_conflict_and_ignores_wrong_color():
    # Sub-add WHITE detection when expected_color=BLACK must not feed promoter;
    # active in_conflict must pause promoter.
    for kind in ("inprocess", "subprocess"):
        if kind == "inprocess":
            w = _make_inprocess(_DuplicateMetadataCamera([]))
        else:
            w = _make_subprocess(_DuplicateIdentifiedCamera([]))
        w._expected_color = BLACK
        w._add_threshold = 0.50
        w._promoter = MagicMock()
        w._promoter.step.return_value = None
        w._move_detector._in_conflict = False
        dets = [_det(5, 5, 1, conf=0.35), _det(6, 6, 0, conf=0.35)]  # WHITE(cls=1), BLACK(cls=0)
        w._promote_stuck_stone(dets, SIZE, SIZE, _empty(), None)
        passed = w._promoter.step.call_args.args[0]
        assert (5, 5) not in passed
        assert (6, 6) in passed

        w._promoter.step.reset_mock()
        w._move_detector._in_conflict = True
        w._promote_stuck_stone(dets, SIZE, SIZE, _empty(), None)
        w._promoter.step.assert_not_called()


def test_opt_in_debug_dump_disabled_by_default_and_bounded_async_10_frames(tmp_path, monkeypatch):
    import json
    import katrain.vision.worker_inprocess as wip

    flag_path = tmp_path / "dump-flag"
    out_dir = tmp_path / "dump-out"
    monkeypatch.setattr(wip, "DUMP_FLAG", str(flag_path))
    monkeypatch.setattr(wip, "DUMP_DIR", str(out_dir))

    # 1) Disabled by default: zero memory buffering, zero files written
    frame = _board_frame([(9, 9, BLACK)])
    cam_off = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(4)])
    w_off = _make_inprocess(cam_off, consistency_frames=3)
    w_off._warp_frame = lambda img: (img, True)
    w_off._detector.detect.return_value = [_det(9, 9, 0, conf=0.92)]
    w_off._running = True
    w_off._loop()
    w_off.flush_debug_dumps()
    assert len(w_off._dump_ring) == 0
    assert not out_dir.exists()

    # 2) Opted in: rolling max 10 frames buffered and dumped asynchronously on trigger events
    flag_path.write_text("1")
    frames_12 = [(_board_frame([(9, 9, BLACK)], seed=i), 1, i + 1, float(i + 2)) for i in range(12)]
    cam_on = _DuplicateMetadataCamera(frames_12)
    w_on = _make_inprocess(cam_on, consistency_frames=3)
    w_on._warp_frame = lambda img: (img, True)
    idx = [0]

    def det_on(_img):
        idx[0] += 1
        # Confirm at frame 12 (frame 9 enters raw, frames 10..12 enter stable_board -> 3 sightings)
        return [_det(9, 9, 0, conf=0.92)] if idx[0] >= 9 else []

    w_on._detector.detect.side_effect = det_on
    w_on._running = True
    w_on._loop()
    w_on.flush_debug_dumps()
    assert len(w_on._dump_ring) == 10
    dump_dirs = sorted(out_dir.iterdir())
    assert len(dump_dirs) == 1
    meta = json.loads((dump_dirs[0] / "meta.json").read_text())
    assert meta["event"] == "move_confirmed"
    assert len(meta["frames"]) == 10
    jpegs = sorted(dump_dirs[0].glob("*.jpg"))
    assert len(jpegs) == 10

    # 3) Bounded cap: pruning keeps at most DUMP_MAX_DIRS (50) dump directories
    monkeypatch.setattr(wip, "DUMP_MAX_DIRS", 5)
    for k in range(7):
        d = out_dir / f"000000000000{k}_ambiguous_stone"
        d.mkdir(parents=True, exist_ok=True)
        (d / "meta.json").write_text("{}")
    w_on._write_debug_dump(
        {"event": "ambiguous_stone", "ts": 9999999999.0, "details": {}, "diag_ring": [], "frames": []}
    )
    assert len(list(out_dir.iterdir())) <= 5

    # 4) Write failure (e.g. out_dir is a regular file) does not crash
    bad_out = tmp_path / "not-a-dir"
    bad_out.write_text("x")
    monkeypatch.setattr(wip, "DUMP_DIR", str(bad_out))
    w_on._write_debug_dump({"event": "board_lost", "ts": 9999999999.1, "details": {}, "diag_ring": [], "frames": []})
    w_on.stop()


def test_opt_in_debug_dump_triggers_on_conflict_ambiguous_illegal_and_board_lost(tmp_path, monkeypatch):
    import json
    import katrain.vision.worker_inprocess as wip

    flag_path = tmp_path / "dump-flag"
    out_dir = tmp_path / "dump-triggers"
    flag_path.write_text("1")
    monkeypatch.setattr(wip, "DUMP_FLAG", str(flag_path))
    monkeypatch.setattr(wip, "DUMP_DIR", str(out_dir))

    # Ambiguous stone (spilled) + move_conflict + board_lost
    expected = _empty()
    expected[9, 9] = BLACK
    frame = _board_frame([(9, 9, BLACK), (9, 10, BLACK)])
    cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(6)])
    w = _make_inprocess(cam, consistency_frames=3)
    w._expected_np = expected.copy()
    w._sync.reset(expected)
    w._sync.set_expected_board(expected, expected_node_id=10)
    w._move_detector.force_sync(expected)
    x, y = grid_to_px(CONFIG, 9.32, 9.0)
    spilled_det = Detection(x_center=x, y_center=y, class_id=0, confidence=0.92, bbox=(x - 20, y - 20, x + 20, y + 20))
    call_idx = [0]

    def warp_fn(img):
        call_idx[0] += 1
        # Frames 1-3: spilled stone triggers ambiguous_stone; Frames 4-6: board not found -> board_lost
        if call_idx[0] <= 3:
            return img, True
        return None, False

    w._warp_frame = warp_fn
    w._detector.detect.return_value = [_det(9, 9, 0, conf=0.95), spilled_det]
    w._running = True
    w._loop()

    # Also trigger move_conflict and illegal_change through the scheduler
    w._maybe_schedule_debug_dump("move_conflict", conflict_id="c1", candidates=((1, 1, 1), (2, 2, 1)))
    w._maybe_schedule_debug_dump("illegal_change", data={"positions": [(3, 3, 1)]})
    w._maybe_schedule_debug_dump("board_lost", data={"diff_count": 12})
    w.flush_debug_dumps()
    w.stop()

    events = {json.loads((d / "meta.json").read_text())["event"] for d in out_dir.iterdir()}
    assert {"ambiguous_stone", "move_conflict", "illegal_change", "board_lost"}.issubset(events)


def test_subprocess_worker_forces_status_publish_on_conflict_resample_and_expected_board():
    import time as _time

    cmd_q = queue.Queue()
    evt_q = queue.Queue()
    status_q = queue.Queue()
    preview_q = queue.Queue()
    w = _VisionWorkerLoop(cmd_q, evt_q, status_q, preview_q, {"auto_exposure": "off"})
    w._board_finder = MagicMock()
    w._board_finder.last_transform_matrix = np.eye(3)
    w._camera = MagicMock(is_connected=True)
    # Simulate a recent status publish (< 1s ago) so non-forced publish would be skipped
    w._last_status_time = _time.monotonic()

    board = _empty()
    # 1) SET_EXPECTED_BOARD forces immediate status publish
    cmd_q.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {"board": board.tolist(), "expected_node_id": 42, "expected_player": "B"},
        )
    )
    w._process_commands()
    st_expected = status_q.get_nowait()
    assert st_expected.expected_node_id == 42
    assert st_expected.conflict_id is None

    # 2) RESAMPLE_CONFLICT forces immediate status publish (clearing conflict_id)
    w._active_conflict_id = "cid-old"
    w._active_conflict_candidates = ((3, 3, BLACK), (4, 4, BLACK))
    w._last_status_time = _time.monotonic()
    cmd_q.put(WorkerCommand(CommandType.RESAMPLE_CONFLICT, {}))
    w._process_commands()
    st_resample = status_q.get_nowait()
    assert st_resample.conflict_id is None
    assert st_resample.conflict_candidates == []

    # 3) move_conflict during loop forces immediate status publish with new conflict_id
    import threading as _threading
    from katrain.vision.worker import ProcessingOverlay

    frame = _board_frame([(3, 3, BLACK), (4, 4, BLACK)])
    cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(5)])
    w2 = _VisionWorkerLoop(queue.Queue(), queue.Queue(), queue.Queue(), queue.Queue(), {"auto_exposure": "off"})
    w2._camera = cam
    w2._enhance_mode = "off"
    w2._add_threshold = 0.5
    w2._overlay = ProcessingOverlay()
    w2._overlay_lock = _threading.Lock()
    w2._detector = MagicMock()
    w2._detector.detect.return_value = [_det(3, 3, 0, conf=0.92), _det(4, 4, 0, conf=0.92)]
    w2._board_finder = MagicMock()
    w2._board_finder.last_transform_matrix = np.eye(3)
    w2._board_finder.last_warp_size = (frame.shape[1], frame.shape[0])
    w2._board_finder.pre_corner_point = []
    w2._board_finder.find_focus.return_value = (frame, True)
    w2._motion_is_stable = lambda _f: True
    w2._averager.n = 1
    w2._move_detector = MoveDetector(consistency_frames=3, miss_grace=2)
    w2._bound = True
    w2._expected_np = board.copy()
    w2._expected_color = BLACK
    w2._move_detector.force_sync(board)
    w2._sync.bind()
    w2._sync.confirm_pose_lock()
    w2._sync.set_expected_board(board, expected_node_id=42)
    w2._last_status_time = _time.monotonic() + 100.0  # guarantee non-forced publish cannot fire
    w2._running = True
    cam.worker = w2
    w2._processing_loop()

    conflict_evts = []
    while True:
        try:
            ev = w2._event_queue.get_nowait()
        except queue.Empty:
            break
        if isinstance(ev, dict) and ev.get("type") == "move_conflict":
            conflict_evts.append(ev)
    assert conflict_evts, "Expected move_conflict event in subprocess worker"
    st_conflict = w2._status_queue.get_nowait()
    assert st_conflict.conflict_id == conflict_evts[-1]["data"]["conflict_id"]


def test_get_board_observation_details_includes_conflict_id():
    svc = VisionService(VisionServiceConfig(enabled=True))
    worker = MagicMock()
    worker.get_status.return_value = WorkerStatus(
        detected_board=_empty().tolist(),
        observation_seq=7,
        frame_usable=True,
        conflict_id="cid-live-7",
    )
    svc._worker = worker
    details = svc.get_board_observation_details()
    assert details["conflict_id"] == "cid-live-7"


def test_premature_illegal_change_suppressed_for_active_pending_move_but_kept_for_real_mismatches():
    """Case A: Active single-cell pending_move counting to 5 frames while SyncStateMachine hits
    illegal_change early (e.g. illegal_change_frames=3) does NOT flash premature illegal_change,
    then confirms cleanly.
    Case B: Claimed-and-rejected, uncounted/wrong-color, multi-stone, or missing mismatch DOES
    still emit illegal_change.
    """
    frame_99 = _board_frame([(9, 9, BLACK)])
    dets_99 = [_det(9, 9, 0, conf=0.67)]  # slow path: above 0.65 ambiguous gate, below 0.75 fast confirm

    # --- Case A (InProcessAdapter & _VisionWorkerLoop) ---
    cam1 = _DuplicateMetadataCamera([(frame_99, 1, i + 1, float(i + 2)) for i in range(6)])
    w1 = _make_inprocess(cam1, consistency_frames=5)
    w1._expected_color = BLACK
    w1._fast_confirm_frames = 3
    w1._fast_confirm_confidence = 0.75
    w1._sync = SyncStateMachine(illegal_change_frames=3)
    w1._sync.bind()
    w1._sync.confirm_pose_lock()
    w1._sync.set_expected_board(_empty(), expected_node_id=10)
    w1._warp_frame = lambda img: (img, True)
    w1._detector.detect.return_value = dets_99
    w1._running = True
    w1._loop()

    evts1 = _events(w1)
    assert not any(isinstance(e, dict) and e.get("type") == "illegal_change" for e in evts1)
    confirmed1 = [e for e in evts1 if isinstance(e, ConfirmedMove)]
    assert len(confirmed1) == 1
    assert (confirmed1[0].row, confirmed1[0].col, confirmed1[0].color) == (9, 9, BLACK)

    cam2 = _DuplicateIdentifiedCamera([(frame_99, i + 1, float(i + 2)) for i in range(6)])
    w2 = _make_subprocess(cam2, consistency_frames=5)
    w2._expected_color = BLACK
    w2._fast_confirm_frames = 3
    w2._fast_confirm_confidence = 0.75
    w2._sync = SyncStateMachine(illegal_change_frames=3)
    w2._sync.bind()
    w2._sync.confirm_pose_lock()
    w2._sync.set_expected_board(_empty(), expected_node_id=10)
    w2._board_finder.find_focus.return_value = (frame_99, True)
    w2._detector.detect.return_value = dets_99
    w2._running = True
    w2._processing_loop()

    evts2 = _events(w2)
    assert not any(isinstance(e, dict) and e.get("type") == "illegal_change" for e in evts2)
    confirmed2 = [e for e in evts2 if isinstance(e, ConfirmedMove)]
    assert len(confirmed2) == 1
    assert (confirmed2[0].row, confirmed2[0].col, confirmed2[0].color) == (9, 9, BLACK)

    # --- Case B1: Claimed-and-released (in _claimed_points) still emits illegal_change ---
    cam_b1 = _DuplicateMetadataCamera([(frame_99, 1, i + 1, float(i + 2)) for i in range(5)])
    wb1 = _make_inprocess(cam_b1, consistency_frames=5)
    wb1._expected_color = BLACK
    wb1._sync = SyncStateMachine(illegal_change_frames=3)
    wb1._sync.bind()
    wb1._sync.confirm_pose_lock()
    wb1._sync.set_expected_board(_empty(), expected_node_id=10)
    prior = ConfirmedMove(col=9, row=9, color=BLACK, observation_seq=1, binding_epoch=1, expected_revision=1)
    obs_99 = _empty()
    obs_99[9, 9] = BLACK
    assert wb1._sync.claim_confirmed_move(prior, obs_99)
    assert wb1._sync.release_confirmed_move(prior.token)
    wb1._warp_frame = lambda img: (img, True)
    wb1._detector.detect.return_value = dets_99
    wb1._running = True
    wb1._loop()
    evts_b1 = _events(wb1)
    assert not any(isinstance(e, ConfirmedMove) for e in evts_b1)
    assert any(isinstance(e, dict) and e.get("type") == "illegal_change" for e in evts_b1)

    # --- Case B2: Uncounted wrong-color stone when BLACK expected still emits illegal_change ---
    frame_w = _board_frame([(9, 9, WHITE)])
    cam_b2 = _DuplicateMetadataCamera([(frame_w, 1, i + 1, float(i + 2)) for i in range(5)])
    wb2 = _make_inprocess(cam_b2, consistency_frames=5)
    wb2._expected_color = BLACK
    wb2._sync = SyncStateMachine(illegal_change_frames=3)
    wb2._sync.bind()
    wb2._sync.confirm_pose_lock()
    wb2._sync.set_expected_board(_empty(), expected_node_id=10)
    wb2._warp_frame = lambda img: (img, True)
    wb2._detector.detect.return_value = [_det(9, 9, 1, conf=0.90)]
    wb2._running = True
    wb2._loop()
    assert any(isinstance(e, dict) and e.get("type") == "illegal_change" for e in _events(wb2))

    # --- Case B3: Multi-stone mismatch still emits illegal_change ---
    frame_multi = _board_frame([(9, 9, BLACK), (10, 10, BLACK)])
    cam_b3 = _DuplicateMetadataCamera([(frame_multi, 1, i + 1, float(i + 2)) for i in range(5)])
    wb3 = _make_inprocess(cam_b3, consistency_frames=5)
    wb3._expected_color = BLACK
    wb3._sync = SyncStateMachine(illegal_change_frames=3)
    wb3._sync.bind()
    wb3._sync.confirm_pose_lock()
    wb3._sync.set_expected_board(_empty(), expected_node_id=10)
    wb3._warp_frame = lambda img: (img, True)
    wb3._detector.detect.return_value = [_det(9, 9, 0, conf=0.90), _det(10, 10, 0, conf=0.90)]
    wb3._running = True
    wb3._loop()
    assert any(isinstance(e, dict) and e.get("type") == "illegal_change" for e in _events(wb3))


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_black_105_force_rearm_clears_claimed_points_and_breaks_livelock(kind, caplog):
    frame = _board_frame([(13, 5, BLACK)])
    det_13_5 = [_det(13, 5, 0, conf=0.92)]
    empty = _empty()

    if kind == "inprocess":
        cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(6)])
        w = _make_inprocess(cam, consistency_frames=3)
        w._warp_frame = lambda img: (img, True)
        run_loop = w._loop
        drain = w._drain_commands
    else:
        cam = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(6)])
        w = _make_subprocess(cam, consistency_frames=3)
        w._board_finder.find_focus.return_value = (frame, True)
        run_loop = w._processing_loop
        drain = w._process_commands

    w._expected_node_id = 10
    w._expected_color = BLACK
    w._detector.detect.return_value = det_13_5
    w._running = True
    run_loop()

    first_confirmed = [e for e in _events(w) if isinstance(e, ConfirmedMove)]
    assert len(first_confirmed) == 1
    move1 = first_confirmed[0]
    assert (move1.row, move1.col, move1.color) == (13, 5, BLACK)
    assert (13, 5, BLACK) in w._sync._claimed_points

    # Simulate transient board_lost + server _rearm_detection(force_rearm=True) + RELEASE_CONFIRMED_MOVE
    w._cmd_queue.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {
                "board": empty.tolist(),
                "expected_node_id": 10,
                "binding_epoch": 1,
                "expected_revision": 1,
                "expected_player": "B",
                "force_rearm": True,
            },
        )
    )
    w._cmd_queue.put(WorkerCommand(CommandType.RELEASE_CONFIRMED_MOVE, {"token": move1.token}))
    drain()
    assert w._sync._claimed_points == set()
    assert w._sync.has_confirmed_move is False

    # Subsequent usable frames re-confirm cleanly with ZERO "claim_confirmed_move rejected" warnings
    if kind == "inprocess":
        cam._entries = [(frame, 1, i + 10, float(i + 12)) for i in range(5)]
    else:
        cam._entries = [(frame, i + 10, float(i + 12)) for i in range(5)]
    caplog.clear()
    w._running = True
    with caplog.at_level("WARNING"):
        run_loop()

    assert "claim_confirmed_move rejected" not in caplog.text
    reconfirmed = [e for e in _events(w) if isinstance(e, ConfirmedMove)]
    assert len(reconfirmed) == 1
    assert (reconfirmed[0].row, reconfirmed[0].col, reconfirmed[0].color) == (13, 5, BLACK)


def test_workers_derive_conf_map_without_redundant_cell_confidences_call():
    frame = _board_frame([(9, 9, BLACK)])
    det = [_det(9, 9, 0, conf=0.88)]

    cam1 = _DuplicateMetadataCamera([(frame, 1, 1, 2.0)])
    w1 = _make_inprocess(cam1, consistency_frames=3)
    w1._warp_frame = lambda img: (img, True)
    w1._detector.detect.return_value = det
    with patch.object(BoardStateExtractor, "cell_confidences", side_effect=AssertionError("redundant call")):
        w1._running = True
        w1._loop()
    assert w1._prev_conf_map == {(9, 9): pytest.approx(0.88)}

    cam2 = _DuplicateIdentifiedCamera([(frame, 1, 2.0)])
    w2 = _make_subprocess(cam2, consistency_frames=3)
    w2._board_finder.find_focus.return_value = (frame, True)
    w2._detector.detect.return_value = det
    with patch.object(BoardStateExtractor, "cell_confidences", side_effect=AssertionError("redundant call")):
        w2._running = True
        w2._processing_loop()
    assert w2._prev_conf_map == {(9, 9): pytest.approx(0.88)}


def test_publish_current_expected_force_rearm_sends_flag_even_when_unchanged():
    from katrain.web.core.physical_play_orchestrator import publish_current_expected

    svc = VisionService(VisionServiceConfig())
    worker = MagicMock()
    svc._worker = worker
    state = {"stones": [], "board_size": [19, 19], "current_node_id": 10, "player_to_move": "B"}
    session = SimpleNamespace(
        game_type="free",
        last_state=state,
        katrain=SimpleNamespace(game=object(), get_state=lambda: state),
    )
    svc.bind_session("s", session=session)
    source = svc.capture_binding_source("s", session)

    assert publish_current_expected(svc, "s", session, source) is True
    worker.send_command.reset_mock()

    # Unchanged target with force_rearm=True must still send SET_EXPECTED_BOARD with force_rearm=True
    publish_current_expected(svc, "s", session, source, force_rearm=True)
    set_cmds = [
        call.args[0]
        for call in worker.send_command.call_args_list
        if call.args[0].action == CommandType.SET_EXPECTED_BOARD
    ]
    assert len(set_cmds) == 1
    assert set_cmds[0].data["force_rearm"] is True


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_bare_release_without_force_rearm_prevents_move_detector_spin(kind, caplog):
    frame = _board_frame([(13, 5, BLACK)])
    det_13_5 = [_det(13, 5, 0, conf=0.92)]

    if kind == "inprocess":
        cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(6)])
        w = _make_inprocess(cam, consistency_frames=3)
        w._warp_frame = lambda img: (img, True)
        run_loop = w._loop
    else:
        cam = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(6)])
        w = _make_subprocess(cam, consistency_frames=3)
        w._board_finder.find_focus.return_value = (frame, True)
        run_loop = w._processing_loop

    w._expected_color = BLACK
    w._detector.detect.return_value = det_13_5
    obs = _empty()
    obs[13, 5] = BLACK
    prior = ConfirmedMove(row=13, col=5, color=BLACK, observation_seq=1, binding_epoch=1, expected_revision=1)
    assert w._sync.claim_confirmed_move(prior, obs) is True
    assert w._sync.release_confirmed_move(prior.token) is True

    w._running = True
    with caplog.at_level("WARNING"):
        run_loop()

    assert "claim_confirmed_move rejected" not in caplog.text
    assert not any(isinstance(e, ConfirmedMove) for e in _events(w))
    assert w._move_detector.leader_for(BLACK) is None


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_pending_illegal_change_suppression_bounded_on_out_of_phase_witness_rejection(kind):
    """Out-of-phase Sync (illegal_change_frames=4) + MoveDetector (consistency_frames=3) with witness_ok=False
    must surface ILLEGAL_CHANGE instead of suppressing forever."""
    from katrain.vision.temporal import FrameAverager

    frame = _board_frame([(9, 9, BLACK)])
    dets = [_det(9, 9, 0, conf=0.80)]

    if kind == "inprocess":
        cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(10)])
        w = _make_inprocess(cam, averager_n=8, consistency_frames=3)
        w._warp_frame = lambda img: (img, True)
        w._witness_cell_unaveraged_detections = MagicMock(return_value=(False, 0.0, []))
        run_loop = w._loop
    else:
        cam = _DuplicateIdentifiedCamera([(frame, i + 1, float(i + 2)) for i in range(10)])
        w = _make_subprocess(cam, consistency_frames=3)
        w._averager = FrameAverager(8)
        w._board_finder.find_focus.return_value = (frame, True)
        w._witness_cell_unaveraged = MagicMock(return_value=(False, 0.0))
        run_loop = w._processing_loop

    w._expected_color = BLACK
    w._sync = SyncStateMachine(illegal_change_frames=4)
    w._sync.bind()
    w._sync.confirm_pose_lock()
    w._sync.set_expected_board(_empty(), expected_node_id=10)
    w._detector.detect.return_value = dets
    w._running = True
    run_loop()

    evts = _events(w)
    assert not any(isinstance(e, ConfirmedMove) for e in evts)
    illegal_evts = [e for e in evts if isinstance(e, dict) and e.get("type") == "illegal_change"]
    assert len(illegal_evts) == 2, "Out-of-phase witness rejection must surface illegal_change on frames 4 and 8"


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_pending_illegal_change_suppression_allows_at_most_one_per_episode_and_resets_when_cleared(kind):
    """Slow confirmation suppresses at most ONE premature illegal_change per episode; if the stone does not
    confirm before a second Sync cycle, the 2nd illegal_change surfaces. Clearing the stone or resetting sync
    starts a fresh episode."""
    frame_99 = _board_frame([(9, 9, BLACK)])
    dets_99 = [_det(9, 9, 0, conf=0.60)]

    if kind == "inprocess":
        cam = _DuplicateMetadataCamera([(frame_99, 1, i + 1, float(i + 2)) for i in range(7)])
        w = _make_inprocess(cam, consistency_frames=8)
        w._warp_frame = lambda img: (img, True)
        run_loop = w._loop
        drain = w._drain_commands
    else:
        cam = _DuplicateIdentifiedCamera([(frame_99, i + 1, float(i + 2)) for i in range(7)])
        w = _make_subprocess(cam, consistency_frames=8)
        w._board_finder.find_focus.return_value = (frame_99, True)
        run_loop = w._processing_loop
        drain = w._process_commands

    w._expected_color = BLACK
    w._fast_confirm_frames = 3
    w._fast_confirm_confidence = 0.75
    w._sync = SyncStateMachine(illegal_change_frames=3)
    w._sync.bind()
    w._sync.confirm_pose_lock()
    w._sync.set_expected_board(_empty(), expected_node_id=10)
    w._detector.detect.return_value = dets_99
    w._running = True
    run_loop()

    evts = _events(w)
    illegal_evts = [e for e in evts if isinstance(e, dict) and e.get("type") == "illegal_change"]
    # Frame 3's illegal_change is suppressed once; frame 6's illegal_change MUST surface!
    assert len(illegal_evts) == 1
    assert (9, 9, BLACK) in w._suppressed_pending_illegal

    # Pruning removes (9, 9, BLACK) once observed_board no longer shows that stone
    w._prune_suppressed_pending_illegal(_empty())
    assert w._suppressed_pending_illegal == set()

    # RESET_SYNC, SET_EXPECTED_BOARD (changed node), and UNBIND all clear suppression memory
    for cmd in (
        WorkerCommand(CommandType.RESET_SYNC),
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {"board": _empty().tolist(), "expected_node_id": 11, "expected_player": "W"},
        ),
        WorkerCommand(CommandType.UNBIND),
    ):
        w._suppressed_pending_illegal.add((9, 9, BLACK))
        w._cmd_queue.put(cmd)
        drain()
        assert w._suppressed_pending_illegal == set()


def test_inprocess_transient_none_frames_do_not_trigger_board_lost_until_three_consecutive():
    """1-2 transient None camera reads reset averager/usable flag without falsely emitting board_lost;
    the 3rd consecutive None frame surfaces board_lost."""
    frame_ok = _board_frame([])
    cam = _DuplicateMetadataCamera(
        [
            (None, 1, 1, 1.0),
            (None, 1, 2, 2.0),
            (frame_ok, 1, 3, 3.0),
            (None, 1, 4, 4.0),
            (None, 1, 5, 5.0),
            (None, 1, 6, 6.0),
        ]
    )
    w = _make_inprocess(cam, consistency_frames=1)
    w._warp_frame = lambda img: (img, True)
    w._sync = SyncStateMachine()
    w._sync.bind()
    w._sync.confirm_pose_lock()
    w._detector.detect.return_value = []
    w._running = True
    w._loop()

    evts = [e for e in _events(w) if isinstance(e, dict) and e.get("type") == "board_lost"]
    assert len(evts) == 1


def test_passive_metering_and_camera_remain_inactive_while_needs_frames_is_false():
    """Active-camera-only contract: while needs_frames() is False (idle launcher/menu/screen play),
    camera reads and passive brightness metering remain completely inactive; when active, _last_bstats
    updates without issuing any runtime request_controls calls."""
    calls = []

    class IdleSpyCamera:
        is_connected = True
        controls_effective = True

        def __init__(self):
            self._gen = 1

        @property
        def controls_generation(self):
            return self._gen

        def request_controls(self, exposure=None, auto_exposure=None):
            self._gen += 1
            calls.append((exposure, auto_exposure))

        def read_frame_with_metadata(self):
            meta = FrameMetadata(1, 1, 1.0, self._gen, self._gen, True, 0.5, True)
            return _board_frame([]), meta

        def is_frame_metadata_current(self, metadata):
            return True

    cam = IdleSpyCamera()
    w = _make_inprocess(cam)
    w._bound = False
    w._monitor = False
    w._viewer_active = False
    w.needs_frames = InProcessAdapter.needs_frames.__get__(w)
    assert w.needs_frames() is False

    orig_read = cam.read_frame_with_metadata
    read_calls = []

    def spy_read():
        read_calls.append(1)
        return orig_read()

    cam.read_frame_with_metadata = spy_read

    orig_pub = InProcessAdapter._publish_status.__get__(w)
    pub_count = 0

    def wrapped_pub(board):
        nonlocal pub_count
        orig_pub(board)
        pub_count += 1
        if pub_count >= 2:
            w._running = False

    w._publish_status = wrapped_pub
    w._running = True
    w._loop()

    assert read_calls == []
    assert calls == []
    assert w._last_bstats is None

    seq = [1]

    def active_read():
        seq[0] += 1
        meta = FrameMetadata(1, seq[0], float(seq[0]), cam._gen, cam._gen, True, 0.5, True)
        return _board_frame([]), meta

    cam.read_frame_with_metadata = active_read
    w._warp_frame = lambda img: (img, True)
    w._detector.detect.return_value = []
    w._bound = True
    assert w.needs_frames() is True
    frames_left = [4]

    def stop_after_active(board):
        orig_pub(board)
        frames_left[0] -= 1
        if frames_left[0] <= 0:
            w._running = False

    w._publish_status = stop_after_active
    w._running = True
    w._loop()

    assert calls == []
    assert w._last_bstats is not None
    assert not hasattr(w, "_ae")
    assert not hasattr(w, "_ae_probe_state")
    assert not hasattr(w, "_last_camera_metadata")


def test_unbind_clears_last_raw_and_bstats_and_glow_pending():
    from katrain.vision.auto_exposure import meter_brightness
    from katrain.vision.ipc import CommandType, WorkerCommand

    w = _make_inprocess(MagicMock())
    w._last_raw = np.zeros((10, 10, 3), dtype=np.uint8)
    w._last_bstats = meter_brightness(np.full((64, 64, 3), 128, dtype=np.uint8))
    w._glow_pending = {(3, 3)}
    w._cmd_queue.put(WorkerCommand(CommandType.UNBIND))
    w._drain_commands()
    assert w._last_raw is None
    assert w._last_bstats is None
    assert w._glow_pending == set()
    assert not hasattr(w, "_last_camera_metadata")
    assert not hasattr(w, "_ae")


class _SubprocessWorkerServiceProxy:
    def __init__(self, worker: _VisionWorkerLoop):
        self._worker = worker

    def send_command(self, cmd: WorkerCommand) -> None:
        self._worker._cmd_queue.put(cmd)

    def get_event(self):
        return _pop_q(self._worker._event_queue)

    def get_status(self):
        return _pop_q(self._worker._status_queue)


def _wire_real_service_and_worker(kind: str, frames_entries, *, consistency_frames: int = 3):
    if kind == "inprocess":
        cam = _DuplicateMetadataCamera(
            [(frame, 1, seq, float(seq + 1)) for seq, frame in enumerate(frames_entries, start=1)]
        )
        worker = _make_inprocess(cam, consistency_frames=consistency_frames)
        worker._warp_frame = lambda img: (img, True)
        worker_proxy = worker
        drain = worker._drain_commands
        run_loop = worker._loop
    else:
        cam = _DuplicateIdentifiedCamera(
            [(frame, seq, float(seq + 1)) for seq, frame in enumerate(frames_entries, start=1)]
        )
        worker = _make_subprocess(cam, consistency_frames=consistency_frames)
        worker._board_finder.find_focus.return_value = (frames_entries[0], True)
        worker_proxy = _SubprocessWorkerServiceProxy(worker)
        drain = worker._process_commands
        run_loop = worker._processing_loop

    worker._bound = False
    worker._binding_epoch = 0
    worker._expected_revision = 0
    worker._expected_np = None
    worker._sync = SyncStateMachine()
    worker._move_detector = MoveDetector(consistency_frames=consistency_frames)

    svc = VisionService(VisionServiceConfig(enabled=True, process_mode=kind, move_confirm_frames=consistency_frames))
    svc._worker = worker_proxy
    return svc, worker, cam, drain, run_loop


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_sessionless_bind_emits_confirmed_move_through_real_vision_service(kind: str, caplog) -> None:
    """Sessionless callers (e.g. Gomoku) keep expected_revision == 0; confirmed moves
    must still emit without claiming sync ownership, while unresolved stones still trigger
    illegal_change mismatches."""
    stone_frame = _board_frame([(9, 9, BLACK)])
    svc, worker, cam, drain, run_loop = _wire_real_service_and_worker(kind, [stone_frame] * 3)
    worker._detector.detect.return_value = [_det(9, 9, 0, conf=0.92)]

    svc.bind_session("gomoku-free-1")
    svc.confirm_pose_lock()
    svc.set_expected_board(_empty())
    drain()

    assert worker._authority_versioned is False
    assert worker._binding_epoch == svc.binding_epoch >= 1
    assert worker._expected_revision == 0

    with caplog.at_level("WARNING"):
        worker._running = True
        run_loop()

    assert "claim_confirmed_move rejected" not in caplog.text
    move = svc.get_confirmed_move()
    assert move is not None
    assert (move.row, move.col, move.color) == (9, 9, BLACK)
    assert move.binding_epoch == svc.binding_epoch
    assert move.expected_revision == 0
    assert worker._move_detector.prev_board[9, 9] == BLACK
    assert worker._sync.has_confirmed_move is False

    # Feed 5 more frames without updating expected_board (simulating downstream rejection
    # like WrongColor): SyncStateMachine must still emit illegal_change for (9, 9, BLACK).
    next_entries = [
        (stone_frame, 1, seq, float(seq + 1)) if kind == "inprocess" else (stone_frame, seq, float(seq + 1))
        for seq in range(4, 9)
    ]
    cam._entries = next_entries
    worker._running = True
    run_loop()

    events = svc.poll_events()
    illegal_events = [evt for evt in events if evt.get("type") == "illegal_change"]
    assert illegal_events
    assert any((9, 9, BLACK) in evt["data"]["positions"] for evt in illegal_events)


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_session_backed_bind_keeps_claim_confirmed_move_gate(kind: str, caplog) -> None:
    """Session-backed callers (Go) keep authority_versioned=True so claim_confirmed_move
    still blocks emissions before versioned expected authority is published."""
    stone_frame = _board_frame([(3, 3, BLACK)])
    svc, worker, _cam, drain, run_loop = _wire_real_service_and_worker(kind, [stone_frame] * 3)
    worker._detector.detect.return_value = [_det(3, 3, 0, conf=0.92)]

    session = SimpleNamespace(katrain=SimpleNamespace(game=object()))
    svc.bind_session("go-1", session=session)
    svc.confirm_pose_lock()
    drain()
    worker._expected_np = _empty()
    worker._sync.set_expected_board(_empty())
    worker._move_detector.force_sync(_empty())

    assert worker._authority_versioned is True
    assert worker._expected_revision == 0

    with caplog.at_level("WARNING"):
        worker._running = True
        run_loop()

    assert "claim_confirmed_move rejected (3,3)" in caplog.text
    assert svc.get_confirmed_move() is None


def test_frame_average_one_bypasses_averager_add_and_skips_all_redundant_witnesses() -> None:
    from katrain.vision.temporal import FrameAverager

    cfg = VisionServiceConfig(
        model_path="repvgg_grid19_320_kl.rknn",
        reference_check="on",
        auto_exposure="off",
        capture_fps=100000,
    ).to_worker_config()
    assert cfg["frame_average"] == 1
    assert cfg["move_confirm_fast_frames"] == 2
    assert cfg["move_confirm_fast_confidence"] == 0.85
    assert cfg["move_confirm_frames"] == 4
    assert cfg["enhance"] == "off"

    empty_frame = _board_frame()
    stone_frame = _board_frame([(3, 3, BLACK)])
    entries = [
        (empty_frame, 1, 1, 1.0),
        (empty_frame, 1, 2, 2.0),
        (stone_frame, 1, 3, 3.0),
        (stone_frame, 1, 4, 4.0),
        (stone_frame, 1, 5, 5.0),
    ]
    cam = _DuplicateMetadataCamera(entries)
    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        worker = InProcessAdapter(cfg, camera=cam, lighting_disabled=True)
    cam.worker = worker
    worker.needs_frames = lambda: True
    worker._geometry = SimpleNamespace(points=None)
    worker._active_extractor = lambda: BoardStateExtractor(CONFIG)
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._maybe_send_preview = MagicMock()
    worker._warp_frame = lambda img: (img, True)

    x, y = _cell_centre(3, 3)

    def detect(image):
        return [_det(3, 3, 0, conf=0.92)] if float(image[y - 10 : y + 10, x - 10 : x + 10, 0].mean()) < 60 else []

    worker._detector.detect.side_effect = detect

    empty = _empty()
    digest = hashlib.sha256(np.asarray(empty, dtype=np.int8, order="C").tobytes()).hexdigest()
    worker.send_command(
        WorkerCommand(
            CommandType.BIND,
            {
                "binding_epoch": 1,
                "source_nonce": "src",
                "worker_generation": "wg",
                "reference_candidate_enabled": True,
            },
        )
    )
    worker.send_command(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {
                "board": empty.tolist(),
                "binding_epoch": 1,
                "expected_revision": 1,
                "expected_node_id": 10,
                "source_nonce": "src",
                "worker_generation": "wg",
                "board_digest": digest,
            },
        )
    )
    worker._drain_commands()
    worker._sync.confirm_pose_lock()

    orig_add = FrameAverager.add
    with patch.object(FrameAverager, "add", autospec=True, side_effect=orig_add) as add_spy:
        worker._running = True
        worker._loop()

    assert add_spy.call_count == 0
    assert worker._detector.detect.call_count == 5
    assert worker._reference is not None
    assert worker._reference_candidate is not None
    confirmed = [e for e in _events(worker) if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (3, 3, BLACK)
    assert confirmed[0].observation_seq == 5

    # Subprocess _VisionWorkerLoop with frame_average=1 + fast confirmation
    sub_cam = _DuplicateIdentifiedCamera([(stone_frame, i + 1, float(i + 2)) for i in range(3)])
    sub = _make_subprocess(sub_cam, consistency_frames=4)
    sub._averager = FrameAverager(1)
    sub._fast_confirm_frames = 2
    sub._fast_confirm_confidence = 0.85
    sub._board_finder.find_focus.return_value = (stone_frame, True)
    sub._detector.detect.return_value = [_det(3, 3, 0, conf=0.92)]

    with patch.object(FrameAverager, "add", autospec=True, side_effect=orig_add) as sub_add_spy:
        sub._running = True
        sub._processing_loop()

    assert sub_add_spy.call_count == 0
    assert sub._detector.detect.call_count == 3
    sub_confirmed = [e for e in _events(sub) if isinstance(e, ConfirmedMove)]
    assert len(sub_confirmed) == 1
    assert (sub_confirmed[0].row, sub_confirmed[0].col, sub_confirmed[0].color) == (3, 3, BLACK)


def test_frame_average_one_bypasses_refresh_and_conflict_witness_and_preserves_monkeypatch() -> None:
    from katrain.vision.temporal import FrameAverager
    from katrain.vision.worker_inprocess import REFERENCE_REFRESH_S

    cfg = VisionServiceConfig(
        model_path="repvgg_grid19_320_kl.rknn",
        reference_check="on",
        auto_exposure="off",
        capture_fps=100000,
    ).to_worker_config()
    empty_frame = _board_frame()
    empty = _empty()
    digest = hashlib.sha256(np.asarray(empty, dtype=np.int8, order="C").tobytes()).hexdigest()

    def _setup_worker(entries):
        cam = _DuplicateMetadataCamera(entries)
        with patch("katrain.vision.worker_inprocess.StoneDetector"):
            w = InProcessAdapter(cfg, camera=cam, lighting_disabled=True)
        cam.worker = w
        w.needs_frames = lambda: True
        w._geometry = SimpleNamespace(points=None)
        w._active_extractor = lambda: BoardStateExtractor(CONFIG)
        w._motion_is_stable = MagicMock(return_value=True)
        w._maybe_send_preview = MagicMock()
        w._warp_frame = lambda img: (img, True)
        w.send_command(
            WorkerCommand(
                CommandType.BIND,
                {
                    "binding_epoch": 1,
                    "source_nonce": "src",
                    "worker_generation": "wg",
                    "reference_candidate_enabled": True,
                },
            )
        )
        w.send_command(
            WorkerCommand(
                CommandType.SET_EXPECTED_BOARD,
                {
                    "board": empty.tolist(),
                    "binding_epoch": 1,
                    "expected_revision": 1,
                    "expected_node_id": 10,
                    "source_nonce": "src",
                    "worker_generation": "wg",
                    "board_digest": digest,
                },
            )
        )
        w._drain_commands()
        w._sync.confirm_pose_lock()
        return w, cam

    orig_add = FrameAverager.add

    # 1) _refresh_reference reuses current_raw_detections -> 0 extra detect() calls
    w_ref, cam_ref = _setup_worker([(empty_frame, 1, 1, 1.0), (empty_frame, 1, 2, 2.0)])
    w_ref._detector.detect.return_value = []
    with patch.object(FrameAverager, "add", autospec=True, side_effect=orig_add) as add_spy:
        w_ref._running = True
        w_ref._loop()
        assert w_ref._reference is not None
        assert w_ref._detector.detect.call_count == 2
        prev_taken_at = w_ref._ref_taken_at
        w_ref._ref_taken_at -= REFERENCE_REFRESH_S + 5.0
        w_ref._reference_refresh_attempt_at = 0.0
        cam_ref._entries = [(empty_frame, 1, 3, 3.0)]
        w_ref._running = True
        w_ref._loop()
    assert add_spy.call_count == 0
    assert w_ref._detector.detect.call_count == 3
    assert w_ref._ref_taken_at > prev_taken_at

    # 2) _reference_check conflict witness reuses current_raw_detections -> 0 extra detect() calls
    w_conf, _ = _setup_worker([(empty_frame, 1, i + 1, float(i + 1)) for i in range(5)])
    w_conf._reference = ReferenceFrame(build_sampler(SIZE, SIZE, CONFIG), to_gray(empty_frame), empty)
    w_conf._reference_position = w_conf._reference_target
    w_conf._reference_origin = (FrameMetadata(1, 1, 1.0, 1, 1, True, 0.0, True), None, w_conf._geometry)
    w_conf._detector.detect.return_value = [_det(9, 9, 0, conf=0.92)]
    with patch.object(FrameAverager, "add", autospec=True, side_effect=orig_add) as add_spy_conf:
        with patch.object(
            ReferenceFrame,
            "unchanged",
            return_value=(np.ones((19, 19), dtype=bool), np.ones((19, 19), dtype=float)),
        ):
            w_conf._running = True
            w_conf._loop()
    assert add_spy_conf.call_count == 0
    assert w_conf._detector.detect.call_count == 5
    assert (9, 9) in w_conf._reference_conflict_attempted
    assert not w_conf._ref_disputed[9, 9]

    # 3) Monkeypatched _witness_reference (without detections kwarg) stays compatible across all 4 callsites
    w_mp, cam_mp = _setup_worker([(empty_frame, 1, 1, 1.0), (empty_frame, 1, 2, 2.0)])
    monkey_calls = []
    expected_after = empty.copy()
    expected_after[3, 3] = BLACK

    def witness_three_arg(src, tgt, on_start=None):
        monkey_calls.append("three_arg")
        if on_start is not None:
            on_start()
        return expected_after.copy() if len(monkey_calls) == 3 else empty.copy()

    w_mp._witness_reference = witness_three_arg
    w_mp._detector.detect.return_value = []
    w_mp._running = True
    w_mp._loop()  # triggers _maybe_capture_reference
    assert monkey_calls == ["three_arg"]

    w_mp._ref_taken_at -= REFERENCE_REFRESH_S + 5.0
    w_mp._reference_refresh_attempt_at = 0.0
    cam_mp._entries = [(empty_frame, 1, 3, 3.0)]
    w_mp._running = True
    w_mp._loop()  # triggers _refresh_reference
    assert monkey_calls == ["three_arg", "three_arg"]

    stone_frame = _board_frame([(3, 3, BLACK)])
    w_mp._detector.detect.return_value = [_det(3, 3, 0, conf=0.92)]
    cam_mp._entries = [(stone_frame, 1, 4, 4.0), (stone_frame, 1, 5, 5.0), (stone_frame, 1, 6, 6.0)]
    w_mp._running = True
    w_mp._loop()  # triggers _stage_reference_candidate
    assert len(monkey_calls) == 3
    assert w_mp._reference_candidate is not None

    w_mp2, _ = _setup_worker([(empty_frame, 1, i + 1, float(i + 1)) for i in range(5)])
    w_mp2._reference = ReferenceFrame(build_sampler(SIZE, SIZE, CONFIG), to_gray(empty_frame), empty)
    w_mp2._reference_position = w_mp2._reference_target
    w_mp2._reference_origin = (FrameMetadata(1, 1, 1.0, 1, 1, True, 0.0, True), None, w_mp2._geometry)
    two_arg_calls = []
    raw_99 = empty.copy()
    raw_99[9, 9] = BLACK
    w_mp2._witness_reference = lambda src, tgt: (two_arg_calls.append("two_arg"), raw_99.copy())[1]
    w_mp2._detector.detect.return_value = [_det(9, 9, 0, conf=0.92)]
    with patch.object(
        ReferenceFrame,
        "unchanged",
        return_value=(np.ones((19, 19), dtype=bool), np.ones((19, 19), dtype=float)),
    ):
        w_mp2._running = True
        w_mp2._loop()
    assert two_arg_calls == ["two_arg"]

    # 4) Observer snapshot still reports contributors == (camera_seq,) when frame_average == 1
    w_obs, _ = _setup_worker([(empty_frame, 1, 7, 7.0)])
    w_obs._detector.detect_observed.return_value = ([], [])
    snaps = []
    w_obs.set_observer(snaps.append, interval=0.0)
    with patch.object(FrameAverager, "add", autospec=True, side_effect=orig_add) as add_spy_obs:
        w_obs._running = True
        w_obs._loop()
    assert add_spy_obs.call_count == 0
    assert len(snaps) == 1
    assert snaps[0]["contributors"] == (7,)


def test_get_board_observation_details_exposes_frame_unusable_reason():
    from katrain.vision.hardware_recovery_gate import HardwareRecoveryGate

    gate = HardwareRecoveryGate()
    svc = VisionService(VisionServiceConfig(), recovery_gate=gate)
    worker = MagicMock()
    svc._worker = worker
    svc._binding_epoch = 2
    svc._expected_revision = 4

    worker.get_status.return_value = WorkerStatus(
        detected_board=_empty().tolist(),
        observation_seq=17,
        camera_stream_generation=1,
        camera_frame_seq=31,
        camera_frame_ts=55.5,
        frame_usable=False,
        frame_unusable_reason="motion",
        expected_node_id=91,
        sync_state="synced",
    )
    details = svc.get_board_observation_details()
    assert details["frame_usable"] is False
    assert details["frame_unusable_reason"] == "motion"
    assert details["board"] == _empty().tolist()

    with gate.try_recovery():
        blocked = svc.get_board_observation_details()
        assert blocked["frame_usable"] is False
        assert blocked["frame_unusable_reason"] == ""
        assert blocked["board"] is None


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_worker_frame_unusable_reason_distinguishes_motion_from_real_failures(kind):
    import time as _time
    from katrain.web.server import _validate_physical_submission

    stone_frame = _board_frame([(3, 3, BLACK)])
    paused_stone_frame = _board_frame([(3, 3, BLACK), (5, 5, BLACK)])
    det_3_3 = [_det(3, 3, 0, conf=0.92)]
    det_3_3_and_5_5 = [_det(3, 3, 0, conf=0.92), _det(5, 5, 0, conf=0.92)]

    seq_counter = [0]

    def next_entry(frame):
        seq_counter[0] += 1
        seq = seq_counter[0]
        ts = float(seq + 10)
        return (frame, 1, seq, ts) if kind == "inprocess" else (frame, seq, ts)

    if kind == "inprocess":
        cam = _DuplicateMetadataCamera([])
        w = _make_inprocess(cam, consistency_frames=3)
        w.needs_frames = InProcessAdapter.needs_frames.__get__(w)
        w._warp_frame = lambda img: (img, True)
        drain = w._drain_commands

        def run_step(frame, *, motion=True, warp_ok=True, dets=None):
            cam._entries = [next_entry(frame)]
            w._motion_is_stable = MagicMock(return_value=motion)
            w._warp_frame = (lambda img: (img, True)) if warp_ok else (lambda _img: (None, False))
            if dets is not None:
                w._detector.detect.return_value = dets
            w._running = True
            w._loop()
            return w.get_status()

    else:
        cam = _DuplicateIdentifiedCamera([])
        w = _make_subprocess(cam, consistency_frames=3)
        w._maybe_publish_status = _VisionWorkerLoop._maybe_publish_status.__get__(w, _VisionWorkerLoop)
        drain = w._process_commands

        def run_step(frame, *, motion=True, warp_ok=True, dets=None, allow_throttled=False):
            cam._entries = [next_entry(frame)]
            w._motion_is_stable = MagicMock(return_value=motion)
            w._board_finder.find_focus.return_value = (frame, True) if warp_ok else (None, False)
            if dets is not None:
                w._detector.detect.return_value = dets
            if allow_throttled:
                w._last_status_time = 0.0
            w._running = True
            w._processing_loop()
            return _pop_q(w._status_queue)

    def _run_step(frame, *, motion=True, warp_ok=True, dets=None, allow_throttled=False):
        if kind == "inprocess":
            return run_step(frame, motion=motion, warp_ok=warp_ok, dets=dets)
        return run_step(frame, motion=motion, warp_ok=warp_ok, dets=dets, allow_throttled=allow_throttled)

    # 1) Usable frame -> frame_usable=True, frame_unusable_reason=""
    w._expected_color = BLACK
    st1 = _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3)
    assert st1 is not None
    assert st1.frame_usable is True
    assert st1.frame_unusable_reason == ""
    assert st1.detected_board is not None
    assert st1.detected_board[3][3] == BLACK
    seq1 = st1.observation_seq
    assert seq1 == 1

    # 2) Motion immediately after usable frame (with recent _last_status_time in subprocess!)
    if kind == "subprocess":
        w._last_status_time = _time.monotonic()
    st_motion = _run_step(stone_frame, motion=False)
    assert st_motion is not None
    assert st_motion.frame_usable is False
    assert st_motion.frame_unusable_reason == "motion"
    assert st_motion.observation_seq == seq1
    assert st_motion.detected_board == st1.detected_board

    # 3) Recovery to usable frame -> published immediately even within 1s throttle in subprocess
    if kind == "subprocess":
        w._last_status_time = _time.monotonic()
    st_rec = _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3)
    assert st_rec is not None
    assert st_rec.frame_usable is True
    assert st_rec.frame_unusable_reason == ""
    assert st_rec.observation_seq == seq1 + 1
    assert st_rec.detected_board is not None
    seq2 = st_rec.observation_seq

    # 4) board_lost + sticky across subsequent motion on same observation_seq
    if kind == "subprocess":
        w._last_status_time = _time.monotonic()
    st_lost = _run_step(stone_frame, motion=True, warp_ok=False)
    assert st_lost is not None
    assert st_lost.frame_usable is False
    assert st_lost.frame_unusable_reason == "board_lost"
    assert st_lost.detected_board is None
    assert st_lost.observation_seq == seq2

    st_lost_motion = _run_step(stone_frame, motion=False, warp_ok=False, allow_throttled=True)
    assert st_lost_motion is not None
    assert st_lost_motion.frame_usable is False
    assert st_lost_motion.frame_unusable_reason == "board_lost"
    assert st_lost_motion.detected_board is None
    assert st_lost_motion.observation_seq == seq2

    # Recover from board_lost
    st_after_lost = _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3)
    assert st_after_lost is not None
    assert st_after_lost.frame_usable is True
    assert st_after_lost.frame_unusable_reason == ""

    # 5) camera_dropout (frame is None) + sticky across subsequent motion
    st_drop = _run_step(None, motion=True)
    assert st_drop is not None
    assert st_drop.frame_usable is False
    assert st_drop.frame_unusable_reason == "camera_dropout"
    assert st_drop.detected_board is None

    st_drop_motion = _run_step(stone_frame, motion=False, allow_throttled=True)
    assert st_drop_motion is not None
    assert st_drop_motion.frame_usable is False
    assert st_drop_motion.frame_unusable_reason == "camera_dropout"
    assert st_drop_motion.detected_board is None

    # Recover
    assert _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3).frame_usable is True

    # 6) degraded (sync_state == "degraded") + sticky across subsequent motion
    w._sync._degraded_enter_seconds = 0.0
    w._keep_threshold = 0.25
    _run_step(stone_frame, motion=True, warp_ok=True, dets=[_det(3, 3, 0, conf=0.30)])
    st_deg = _run_step(stone_frame, motion=True, warp_ok=True, dets=[_det(3, 3, 0, conf=0.30)])
    assert st_deg is not None
    assert w._sync.state == SyncState.DEGRADED
    assert st_deg.frame_usable is False
    assert st_deg.frame_unusable_reason == "degraded"
    assert st_deg.detected_board is None

    st_deg_motion = _run_step(stone_frame, motion=False, allow_throttled=True)
    assert st_deg_motion is not None
    assert st_deg_motion.frame_usable is False
    assert st_deg_motion.frame_unusable_reason == "degraded"
    assert st_deg_motion.detected_board is None

    # Recover via RESET_SYNC (subprocess keeps _last_detected_board across RESET_SYNC;
    # inprocess clears _last_published_board without nulling _last_stable_board)
    w._keep_threshold = 0.35
    w._last_stable_board = _empty()
    w._last_stable_board[3, 3] = BLACK
    if kind == "subprocess":
        w._last_detected_board = w._last_stable_board.tolist()
    else:
        w._last_published_board = w._last_stable_board.copy()
    w._cmd_queue.put(WorkerCommand(CommandType.RESET_SYNC))
    drain()
    assert w._last_stable_board is not None
    if kind == "subprocess":
        assert w._last_detected_board is not None
    else:
        assert w._last_published_board is None
    assert _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3).frame_usable is True

    # 7) hint_gate (transient, clears to "motion" when gate allows next frame)
    w._cmd_queue.put(
        WorkerCommand(
            CommandType.BEGIN_HINT_LIGHTING,
            {"token": "tok-hint", "points": [[9, 9]], "binding_epoch": 1, "started_at": 1.0},
        )
    )
    drain()
    w._cmd_queue.put(
        WorkerCommand(
            CommandType.FINISH_HINT_LIGHTING,
            {"token": "tok-hint", "shown_at": 9999.0, "dark": True},
        )
    )
    drain()
    st_hint = _run_step(stone_frame, motion=True)
    assert st_hint is not None
    assert st_hint.frame_usable is False
    assert st_hint.frame_unusable_reason == "hint_gate"
    assert st_hint.detected_board is None

    # Allow next frame (camera_ts > 9999.0) with motion -> must NOT stay stuck in hint_gate
    seq_counter[0] = 10050
    st_hint_motion = _run_step(stone_frame, motion=False)
    assert st_hint_motion is not None
    assert st_hint_motion.frame_usable is False
    assert st_hint_motion.frame_unusable_reason == "motion"
    assert st_hint_motion.detected_board is None

    # Recover to usable frame
    assert _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3).frame_usable is True

    # 8) idle (not needs_frames()) clears board and does not stick across motion once re-bound
    w._bound = False
    w._monitor = False
    w._viewer_active = False
    assert w.needs_frames() is False
    with patch("katrain.vision.worker_inprocess.time.sleep", side_effect=lambda _s: setattr(w, "_running", False)):
        with patch("katrain.vision.worker.time.sleep", side_effect=lambda _s: setattr(w, "_running", False)):
            w._running = True
            (w._loop if kind == "inprocess" else w._processing_loop)()
    st_idle = w.get_status() if kind == "inprocess" else _pop_q(w._status_queue)
    assert st_idle is not None
    assert st_idle.frame_usable is False
    assert st_idle.frame_unusable_reason == "idle"
    assert st_idle.detected_board is None

    w._bound = True
    st_idle_motion = _run_step(stone_frame, motion=False)
    assert st_idle_motion is not None
    assert st_idle_motion.frame_usable is False
    assert st_idle_motion.frame_unusable_reason == "motion"
    assert st_idle_motion.detected_board is None

    # Recover usable frame before pause tests
    st_pre_pause = _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3)
    assert st_pre_pause.frame_usable is True

    # 9) paused preserves live detected_board on stable visible frame, fails closed in _validate_physical_submission,
    #    stays "paused" during motion while paused, and transitions to "motion" immediately after RESUME_DETECTION
    w._cmd_queue.put(WorkerCommand(CommandType.PAUSE_DETECTION))
    drain()
    # Two frames so 2-frame voting settles (5, 5) into live observed board while paused
    st_paused_1 = _run_step(paused_stone_frame, motion=True, warp_ok=True, dets=det_3_3_and_5_5)
    assert st_paused_1 is not None
    assert st_paused_1.frame_usable is False
    assert st_paused_1.frame_unusable_reason == "paused"
    st_paused = _run_step(paused_stone_frame, motion=True, warp_ok=True, dets=det_3_3_and_5_5, allow_throttled=True)
    assert st_paused is not None
    assert st_paused.frame_usable is False
    assert st_paused.frame_unusable_reason == "paused"
    assert st_paused.detected_board is not None
    assert st_paused.detected_board[5][5] == BLACK

    svc = VisionService(VisionServiceConfig())
    svc._worker = SimpleNamespace(get_status=lambda: st_paused, send_command=lambda _c: None)
    session = SimpleNamespace(katrain=SimpleNamespace(game=object()))
    svc.bind_session("s1", session=session)
    val_res = _validate_physical_submission(
        SimpleNamespace(state=SimpleNamespace(physical_play=None)),
        svc,
        "s1",
        session,
        5,
        5,
        BLACK,
        expected_node_id=10,
        expected_color="B",
        binding_epoch=svc.binding_epoch,
        expected_revision=svc.expected_revision,
        move_seq=st_paused.observation_seq,
    )
    assert val_res.ok is False
    assert val_res.reason == "observation_unusable"

    st_paused_motion = _run_step(paused_stone_frame, motion=False, allow_throttled=True)
    assert st_paused_motion is not None
    assert st_paused_motion.frame_usable is False
    assert st_paused_motion.frame_unusable_reason == "paused"

    w._cmd_queue.put(WorkerCommand(CommandType.RESUME_DETECTION))
    drain()
    if kind == "subprocess":
        w._last_status_time = _time.monotonic()
    st_resume_motion = _run_step(paused_stone_frame, motion=False)
    assert st_resume_motion is not None
    assert st_resume_motion.frame_usable is False
    assert st_resume_motion.frame_unusable_reason == "motion"

    # 10) Worker-specific checks
    if kind == "inprocess":
        # 10a) usb_recovery via _usb_waiting_fresh -> transient, clears to "motion"
        assert _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3).frame_usable is True
        w._usb_waiting_fresh = True
        w._usb_resumed_at = 999999.0
        st_usb = _run_step(stone_frame, motion=True)
        assert st_usb.frame_usable is False
        assert st_usb.frame_unusable_reason == "usb_recovery"
        assert st_usb.detected_board is None

        w._usb_resumed_at = 0.0
        st_usb_motion = _run_step(stone_frame, motion=False)
        assert st_usb_motion.frame_usable is False
        assert st_usb_motion.frame_unusable_reason == "motion"
        assert st_usb_motion.detected_board is None

        # 10b) exposure (blown-out 255 frame) -> sticky across subsequent motion
        assert _run_step(stone_frame, motion=True, warp_ok=True, dets=det_3_3).frame_usable is True
        blown_out = np.full((SIZE, SIZE, 3), 255, dtype=np.uint8)
        st_exp = _run_step(blown_out, motion=True, warp_ok=True, dets=[])
        assert st_exp.frame_usable is False
        assert st_exp.frame_unusable_reason == "exposure"
        assert st_exp.detected_board is None

        st_exp_motion = _run_step(stone_frame, motion=False)
        assert st_exp_motion.frame_usable is False
        assert st_exp_motion.frame_unusable_reason == "exposure"
        assert st_exp_motion.observation_seq == st_exp.observation_seq
        assert st_exp_motion.detected_board is None

        # 10c) local_window bad light -> exposure + clears detected_board
        from tests.test_vision.test_local_confirmation_window import (
            command as local_cmd,
            open_window as open_local_win,
            prepare as prepare_local,
            run as run_local,
            worker as make_local_worker,
        )

        lw, lcam = make_local_worker()
        prepare_local(lw, lcam)
        open_local_win(lw, "turn-exp")
        run_local(lw, lcam, n=1, image=np.full((240, 240, 3), 255, dtype=np.uint8))
        st_lw_exp = lw.get_status()
        assert st_lw_exp.frame_usable is False
        assert st_lw_exp.frame_unusable_reason == "exposure"
        assert st_lw_exp.detected_board is None
        local_cmd(lw, "CANCEL_LOCAL_WINDOW", token="turn-exp")

        # 10d) _last_published_board cleared on _usb_boundary, FINISH_HINT_LIGHTING, and lifecycle commands
        w._last_published_board = _empty()
        w._usb_requested.set()
        assert w._usb_boundary() is True
        st_usb_boundary = w.get_status()
        assert st_usb_boundary.frame_usable is False
        assert st_usb_boundary.frame_unusable_reason == "usb_recovery"
        assert st_usb_boundary.detected_board is None
        assert w._last_published_board is None
        w.end_usb_recovery()
        w._usb_waiting_fresh = False

        w._last_published_board = _empty()
        w._bound = True
        w._game_over = False
        w._paused = False
        w._expected_np = _empty()
        w._hint_gate.begin("tok-fin", {(9, 9)}, started_at=1.0)
        w._cmd_queue.put(
            WorkerCommand(CommandType.FINISH_HINT_LIGHTING, {"token": "tok-fin", "shown_at": 2.0, "dark": True})
        )
        drain()
        assert w._last_published_board is None

        for lifecycle_cmd in (
            WorkerCommand(CommandType.RESAMPLE_CONFLICT),
            WorkerCommand(CommandType.BIND, {"binding_epoch": 2}),
            WorkerCommand(CommandType.UNBIND),
            WorkerCommand(CommandType.SET_MONITOR, {"active": False}),
            WorkerCommand(CommandType.SET_GAME_OVER, {"ended": True, "binding_epoch": 2}),
        ):
            w._last_published_board = _empty()
            if lifecycle_cmd.action == CommandType.SET_GAME_OVER:
                w._binding_epoch = 2
            w._cmd_queue.put(lifecycle_cmd)
            drain()
            assert w._last_published_board is None
    else:
        # 10e) Subprocess ConfirmedMove immediately publishes matching observation_seq and detected_board
        # even when _last_status_time is recent (< 1.0s)
        w._binding_epoch = 1
        w._expected_revision = 1
        w._expected_np = _empty()
        w._sync.reset(_empty())
        w._sync.set_expected_board(_empty(), expected_node_id=10)
        w._move_detector.force_sync(_empty())
        w._prev_observed_board = _empty()
        w._last_stable_board = _empty()
        # Drain any queued status/events
        while _pop_q(w._status_queue) is not None:
            pass
        while _pop_q(w._event_queue) is not None:
            pass

        confirm_frame = _board_frame([(9, 9, BLACK)])
        det_9_9 = [_det(9, 9, 0, conf=0.92)]
        cam._entries = [next_entry(confirm_frame) for _ in range(4)]
        w._motion_is_stable = MagicMock(return_value=True)
        w._board_finder.find_focus.return_value = (confirm_frame, True)
        w._detector.detect.return_value = det_9_9
        w._last_status_time = _time.monotonic() + 100.0  # block non-forced 1 Hz throttle
        w._running = True
        w._processing_loop()

        evts = _events(w)
        confirmed = [e for e in evts if isinstance(e, ConfirmedMove)]
        assert len(confirmed) == 1
        assert (confirmed[0].row, confirmed[0].col, confirmed[0].color) == (9, 9, BLACK)
        st_conf = _pop_q(w._status_queue)
        assert st_conf is not None
        assert st_conf.observation_seq == confirmed[0].observation_seq
        assert st_conf.frame_usable is True
        assert st_conf.frame_unusable_reason == ""
        assert st_conf.detected_board is not None
        assert st_conf.detected_board[9][9] == BLACK

        # 10f) Subprocess clears _last_detected_board on UNBIND, SET_MONITOR(False), SET_GAME_OVER(ended=True)
        for cmd_obj in (
            WorkerCommand(CommandType.UNBIND),
            WorkerCommand(CommandType.SET_MONITOR, {"active": False}),
            WorkerCommand(CommandType.SET_GAME_OVER, {"ended": True, "binding_epoch": 1}),
        ):
            w._last_detected_board = _empty().tolist()
            w._bound = False
            w._binding_epoch = 1
            w._cmd_queue.put(cmd_obj)
            drain()
            assert w._last_detected_board is None


def test_inprocess_confirmed_move_publishes_status_before_emitting_event() -> None:
    """InProcessAdapter must publish fresh WorkerStatus BEFORE emitting ConfirmedMove
    and BEFORE _maybe_send_preview so the 20ms poller never reads observation_seq == k - 1."""
    stone_frame = _board_frame([(9, 9, BLACK)])
    svc, worker, _cam, drain, run_loop = _wire_real_service_and_worker(
        "inprocess", [stone_frame] * 3, consistency_frames=3
    )
    worker._detector.detect.return_value = [_det(9, 9, 0, conf=0.92)]

    session = SimpleNamespace(katrain=SimpleNamespace(game=object()))
    svc.bind_session("go-prepublish", session=session)
    svc.confirm_pose_lock()
    source = svc.capture_binding_source("go-prepublish", session)
    svc.publish_expected_from_stones(source, [], expected_node_id=10, expected_player="B")
    drain()

    status_at_emit = []
    orig_emit = worker._emit_event

    def spy_emit(event):
        if isinstance(event, ConfirmedMove):
            status_at_emit.append((event, worker.get_status()))
        return orig_emit(event)

    worker._emit_event = spy_emit

    status_at_preview = []

    def spy_preview(_warped, _detections=None):
        move = svc.get_confirmed_move()
        if move is not None:
            status_at_preview.append((move, worker.get_status()))

    worker._maybe_send_preview = spy_preview

    worker._running = True
    run_loop()

    assert len(status_at_emit) == 1
    confirmed_emit, st_emit = status_at_emit[0]
    assert st_emit is not None
    assert st_emit.observation_seq == confirmed_emit.observation_seq
    assert st_emit.frame_usable is True
    assert st_emit.frame_unusable_reason == ""
    assert st_emit.detected_board is not None
    assert st_emit.detected_board[9][9] == BLACK

    assert len(status_at_preview) == 1
    confirmed_prev, st_prev = status_at_preview[0]
    assert st_prev is not None
    assert st_prev.observation_seq == confirmed_prev.observation_seq
    assert st_prev.frame_usable is True
    assert st_prev.frame_unusable_reason == ""
    assert st_prev.detected_board is not None
    assert st_prev.detected_board[9][9] == BLACK


def test_set_local_confirmation_mode_status_consistency() -> None:
    """SET_LOCAL_CONFIRMATION_MODE must never emit a contradictory (frame_usable=True, detected_board=None)
    snapshot or leak stale unusable reasons across mode switches, and must stay consistent on no-op."""
    stone_frame = _board_frame([(3, 3, BLACK)])
    cam = _DuplicateMetadataCamera([(stone_frame, 1, 1, 1.0)])
    w = _make_inprocess(cam, consistency_frames=3)
    w.needs_frames = InProcessAdapter.needs_frames.__get__(w)
    w._warp_frame = lambda img: (img, True)
    w._detector.detect.return_value = [_det(3, 3, 0, conf=0.92)]

    # Step 1: Usable frame -> frame_usable=True, detected_board!=None
    w._running = True
    w._loop()
    st_usable = w.get_status()
    assert st_usable.frame_usable is True
    assert st_usable.frame_unusable_reason == ""
    assert st_usable.detected_board is not None
    assert st_usable.detected_board[3][3] == BLACK

    # Step 2: No-op command on usable state preserves usable board rather than emitting (True, None)
    w.send_command(
        WorkerCommand(
            CommandType.SET_LOCAL_CONFIRMATION_MODE,
            {"enabled": False, "session_id": None, "game_id": None, "mode_generation": 1},
        )
    )
    w._drain_commands()
    st_noop_usable = w.get_status()
    assert st_noop_usable.local_confirmation_mode_generation == 1
    assert not (st_noop_usable.frame_usable and st_noop_usable.detected_board is None)
    assert st_noop_usable.frame_usable is True
    assert st_noop_usable.detected_board == st_usable.detected_board

    # Step 3: No-op command during same-seq motion keeps motion state intact
    cam._entries = [(stone_frame, 1, 2, 2.0)]
    w._motion_is_stable = MagicMock(return_value=False)
    w._running = True
    w._loop()
    assert w.get_status().frame_unusable_reason == "motion"
    w.send_command(
        WorkerCommand(
            CommandType.SET_LOCAL_CONFIRMATION_MODE,
            {"enabled": False, "session_id": None, "game_id": None, "mode_generation": 2},
        )
    )
    w._drain_commands()
    st_noop_motion = w.get_status()
    assert st_noop_motion.local_confirmation_mode_generation == 2
    assert st_noop_motion.frame_usable is False
    assert st_noop_motion.frame_unusable_reason == "motion"
    assert st_noop_motion.detected_board == st_usable.detected_board

    # Step 4: Mode change from usable state resets frame_usable=False, reason="", detected_board=None
    w._motion_is_stable = MagicMock(return_value=True)
    cam._entries = [(stone_frame, 1, 3, 3.0)]
    w._running = True
    w._loop()
    assert w.get_status().frame_usable is True
    w.send_command(
        WorkerCommand(
            CommandType.SET_LOCAL_CONFIRMATION_MODE,
            {"enabled": True, "session_id": "s-local", "game_id": "g-local", "mode_generation": 3},
        )
    )
    w._drain_commands()
    st_switch_on = w.get_status()
    assert st_switch_on.local_confirmation_mode is True
    assert st_switch_on.frame_usable is False
    assert st_switch_on.frame_unusable_reason == ""
    assert st_switch_on.detected_board is None

    # Step 5: Mode change from stale motion reason also clears frame_unusable_reason=""
    w._frame_usable = False
    w._frame_unusable_reason = "motion"
    w.send_command(
        WorkerCommand(
            CommandType.SET_LOCAL_CONFIRMATION_MODE,
            {"enabled": False, "session_id": "s-local", "game_id": "g-local", "mode_generation": 4},
        )
    )
    w._drain_commands()
    st_switch_off = w.get_status()
    assert st_switch_off.local_confirmation_mode is False
    assert st_switch_off.frame_usable is False
    assert st_switch_off.frame_unusable_reason == ""
    assert st_switch_off.detected_board is None

    # Step 6: Guard against artificial (_frame_usable=True, _last_published_board=None) on no-op
    w._frame_usable = True
    w._last_published_board = None
    w.send_command(
        WorkerCommand(
            CommandType.SET_LOCAL_CONFIRMATION_MODE,
            {"enabled": False, "session_id": "s-local", "game_id": "g-local", "mode_generation": 5},
        )
    )
    w._drain_commands()
    st_guarded = w.get_status()
    assert st_guarded.frame_usable is False
    assert st_guarded.detected_board is None
