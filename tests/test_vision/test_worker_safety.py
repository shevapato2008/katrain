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

from katrain.vision.board_state import BLACK, EMPTY, WHITE, BoardStateExtractor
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


def test_empty_center_hover_with_5x5_neighbor_zncc_anomalies_routes_to_review_not_auto_submit():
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
    assert not any(isinstance(e, ConfirmedMove) for e in evts)
    ambig = [e for e in evts if isinstance(e, dict) and e.get("type") == "ambiguous_stone"]
    assert len(ambig) == 1
    assert ambig[0]["data"]["row"] == 9 and ambig[0]["data"]["col"] == 9
    assert ambig[0]["data"]["reason"] == "neighborhood_changed"


def test_unaveraged_single_frame_witness_blocks_averager_ghost_after_hand_leaves():
    stone_img = _board_frame([(5, 5, BLACK)])
    empty_img = _board_frame()
    entries = [(stone_img, 1, i + 1, float(i + 2)) for i in range(2)] + [
        (empty_img, 1, 3, 4.0),
    ]
    cam = _DuplicateMetadataCamera(entries)
    worker = _make_inprocess(cam, ref_mode="off", averager_n=8, consistency_frames=3)
    worker._warp_frame = lambda img: (img, True)

    # Averaged frame still has dark residual at (5,5) on frame 3, whereas raw unaveraged frame is empty!
    x, y = _cell_centre(5, 5)

    def detect(image):
        return [_det(5, 5, 0, conf=0.80)] if float(image[y - 10 : y + 10, x - 10 : x + 10, 0].mean()) < 110 else []

    worker._detector.detect.side_effect = detect
    worker._running = True
    worker._loop()

    evts = _events(worker)
    assert not any(isinstance(e, ConfirmedMove) for e in evts)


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
        "binding_epoch": 3,
        "expected_revision": 5,
        "expected_node_id": 88,
        "sync_state": "synced",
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


def test_off_grid_stone_routes_to_ambiguous_not_auto_submit():
    frame = _board_frame([(9, 9, BLACK)])
    cam = _DuplicateMetadataCamera([(frame, 1, i + 1, float(i + 2)) for i in range(3)])
    w = _make_inprocess(cam, consistency_frames=3)
    w._warp_frame = lambda img: (img, True)
    x, y = grid_to_px(CONFIG, 9.36, 9.0)
    w._detector.detect.return_value = [
        Detection(x_center=x, y_center=y, class_id=0, confidence=0.92, bbox=(x - 20, y - 20, x + 20, y + 20))
    ]
    w._running = True
    w._loop()

    evts = _events(w)
    assert not any(isinstance(e, ConfirmedMove) for e in evts)
    ambig = [e for e in evts if isinstance(e, dict) and e.get("type") == "ambiguous_stone"]
    assert len(ambig) == 1
    assert ambig[0]["data"]["reason"] == "off_grid"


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
