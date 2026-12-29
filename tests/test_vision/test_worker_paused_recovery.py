"""Tests for paused-state BOARD_LOST / DEGRADED recovery (Move 114 deadlock fix)."""

from __future__ import annotations

import queue
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np

from katrain.web.core.physical_play import PhysicalPlayConfig
from katrain.web.core.physical_play_orchestrator import PhysicalPlayOrchestrator
from katrain.vision.board_state import BLACK, WHITE, BoardStateExtractor
from katrain.vision.camera import FrameMetadata
from katrain.vision.config import DEFAULT_MARGIN_CELLS, BoardConfig
from katrain.vision.ipc import CommandType, ConfirmedMove, WorkerCommand
from katrain.vision.stone_detector import Detection
from katrain.vision.sync import SyncState
from katrain.vision.worker import ProcessingOverlay, _VisionWorkerLoop
from katrain.vision.worker_inprocess import InProcessAdapter
from tests.test_vision.board_state_corpus import grid_to_px

SIZE = 1056
CONFIG = BoardConfig(margin_cells=DEFAULT_MARGIN_CELLS)


def _empty() -> np.ndarray:
    return np.zeros((19, 19), dtype=int)


def _board_frame(val: int = 140) -> np.ndarray:
    return np.full((SIZE, SIZE, 3), val, np.uint8)


def _det(row: int, col: int, cls: int, conf: float = 0.9) -> Detection:
    x, y = grid_to_px(CONFIG, float(col), float(row))
    return Detection(x_center=x, y_center=y, class_id=cls, confidence=conf, bbox=(x - 20, y - 20, x + 20, y + 20))


class _SeqMetadataCamera:
    is_connected = True

    def __init__(self, entries):
        self._entries = list(entries)
        self.worker = None

    def is_frame_metadata_current(self, metadata):
        return metadata.stream_generation == 1

    def read_frame_with_metadata(self):
        frame, seq, ts = self._entries.pop(0)
        if not self._entries:
            self.worker._running = False
        if frame is None:
            return None, None
        meta = FrameMetadata(1, seq, ts, 1, 1, True, 0.0, True)
        return frame, meta


class _SeqIdentifiedCamera:
    is_connected = True

    def __init__(self, entries):
        self._entries = list(entries)
        self.worker = None

    def read_frame_identified(self):
        frame, seq, ts = self._entries.pop(0)
        if not self._entries:
            self.worker._running = False
        return frame, seq, ts


def _make_inprocess(camera):
    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        worker = InProcessAdapter(
            {
                "board_size": 19,
                "enhance": "off",
                "auto_exposure": "off",
                "capture_fps": 100000,
                "reference_check": "off",
                "frame_average": 1,
                "move_confirm_frames": 3,
                "move_confirm_fast_frames": 3,
            },
            camera=camera,
            lighting_disabled=True,
        )
    camera.worker = worker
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


def _make_subprocess(camera):
    w = _VisionWorkerLoop(
        queue.Queue(),
        queue.Queue(),
        queue.Queue(),
        queue.Queue(),
        {
            "auto_exposure": "off",
            "enhance": "off",
            "frame_average": 1,
            "move_confirm_frames": 3,
            "move_confirm_fast_frames": 3,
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
    while True:
        if hasattr(worker, "get_event"):
            evt = worker.get_event()
        else:
            try:
                evt = worker._event_queue.get_nowait()
            except queue.Empty:
                evt = None
        if evt is None:
            break
        out.append(evt)
    return out


def _stones_board(n_stones: int) -> tuple[np.ndarray, list[Detection]]:
    board = _empty()
    dets = []
    idx = 0
    for r in range(2, 18):
        for c in range(2, 18):
            if idx >= n_stones:
                return board, dets
            color = BLACK if idx % 2 == 0 else WHITE
            board[r, c] = color
            dets.append(_det(r, c, 0 if color == BLACK else 1, conf=0.92))
            idx += 1
    return board, dets


def test_inprocess_worker_recovers_board_lost_during_pause_reason_lag_and_publishes_board():
    """Exact Move 114 sequence: bound + BOARD_LOST + PAUSE_DETECTION + clean 110-stone frame."""
    board_110, dets_110 = _stones_board(110)
    expected_111 = board_110.copy()
    expected_111[1, 3] = WHITE  # AI White move 114 at (1, 3)

    frame = _board_frame(140)
    cam = _SeqMetadataCamera([(frame, 1, 10.0), (frame, 2, 11.0)])
    worker = _make_inprocess(cam)
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = dets_110

    # Establish prev=110 stones, then AI plays (1,3)W -> expected=111 stones, then BOARD_LOST + PAUSED
    worker._sync.set_expected_board(board_110, expected_node_id=113)
    worker._sync.update(board_110.copy(), mean_confidence=0.95, timestamp=9.0)
    worker._expected_np = expected_111.copy()
    worker._sync.set_expected_board(expected_111, expected_node_id=114)
    worker._sync.update(None, mean_confidence=0.0, board_detected=False, timestamp=9.5)
    assert worker._sync.state == SyncState.BOARD_LOST

    worker._cmd_queue.put(WorkerCommand(action=CommandType.PAUSE_DETECTION))
    worker._running = True
    worker._loop()

    evts = _events(worker)
    types = [e["type"] for e in evts if isinstance(e, dict)]
    assert "board_reacquired" in types
    assert "illegal_change" not in types
    assert not any(isinstance(e, ConfirmedMove) for e in evts)
    assert worker._sync.state == SyncState.SYNCED
    assert worker._frame_unusable_reason == "paused"
    status = worker.get_status()
    assert status.detected_board is not None
    assert np.array_equal(np.array(status.detected_board), board_110)


def test_inprocess_worker_blocks_paused_recovery_when_exposure_not_ok_and_resets_degraded_timer():
    """Overexposed frame (exposure_ok=False) with _geometry set must never clear BOARD_LOST and must reset DEGRADED timer."""
    overexposed = _board_frame(255)
    cam = _SeqMetadataCamera([(overexposed, 1, 10.0)])
    worker = _make_inprocess(cam)
    assert worker._geometry is not None
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = []
    worker._paused = True
    worker._sync.update(None, mean_confidence=0.0, board_detected=False, timestamp=9.0)
    assert worker._sync.state == SyncState.BOARD_LOST

    worker._running = True
    worker._loop()
    assert worker._sync.state == SyncState.BOARD_LOST
    assert worker._frame_unusable_reason == "exposure"
    assert worker.get_status().detected_board is None

    # DEGRADED + exposure_ok=False resets _degraded_recovery_start
    cam2 = _SeqMetadataCamera([(overexposed, 2, 20.0)])
    worker2 = _make_inprocess(cam2)
    assert worker2._geometry is not None
    worker2._warp_frame = lambda img: (img, True)
    worker2._detector.detect.return_value = []
    worker2._paused = True
    worker2._sync._state = SyncState.DEGRADED
    worker2._sync._degraded_recovery_start = 18.0

    worker2._running = True
    worker2._loop()
    assert worker2._sync.state == SyncState.DEGRADED
    assert worker2._sync._degraded_recovery_start is None

    # DEGRADED + board_detected=False on not-board-detected branch also resets _degraded_recovery_start
    cam3 = _SeqMetadataCamera([(_board_frame(140), 3, 30.0)])
    worker3 = _make_inprocess(cam3)
    worker3._warp_frame = lambda img: (None, False)
    worker3._paused = True
    worker3._sync._state = SyncState.DEGRADED
    worker3._sync._degraded_recovery_start = 28.0

    worker3._running = True
    worker3._loop()
    assert worker3._sync.state == SyncState.DEGRADED
    assert worker3._sync._degraded_recovery_start is None


def test_standalone_setup_mode_retains_frame_demand_and_recovers_from_board_lost():
    """Standalone ENTER_SETUP_MODE (_bound=False, _monitor=False) retains needs_frames() and recovers from BOARD_LOST."""
    target, target_dets = _stones_board(12)
    frame = _board_frame(140)
    cam = _SeqMetadataCamera([(frame, 1, 10.0)])
    worker = _make_inprocess(cam)
    worker._bound = False
    worker._monitor = False
    worker._viewer_active = False
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = target_dets

    worker._sync.enter_setup_mode(target, setup_id="tsumego-1")
    worker._sync.update(None, mean_confidence=0.0, board_detected=False, timestamp=9.0)
    assert worker._sync.state == SyncState.BOARD_LOST
    assert worker._setup_active() is True
    assert worker.needs_frames() is True

    # Recover while paused -> returns to SETUP_IN_PROGRESS
    worker._paused = True
    worker._running = True
    worker._loop()
    assert worker._sync.state == SyncState.SETUP_IN_PROGRESS
    assert worker.needs_frames() is True
    types = [e["type"] for e in _events(worker) if isinstance(e, dict)]
    assert "board_reacquired" in types

    # Also verify legacy worker _setup_active() / needs_frames()
    cam_sub = _SeqIdentifiedCamera([(frame, 1, 10.0)])
    sub = _make_subprocess(cam_sub)
    sub._bound = False
    sub._monitor = False
    sub._viewer_active = False
    sub._board_finder.find_focus.return_value = (frame, True)
    sub._detector.detect.return_value = target_dets
    sub._sync.enter_setup_mode(target, setup_id="tsumego-2")
    sub._sync.update(None, mean_confidence=0.0, board_detected=False, timestamp=9.0)
    assert sub._sync.state == SyncState.BOARD_LOST
    assert sub._setup_active() is True
    assert sub.needs_frames() is True
    sub._paused = True
    sub._running = True
    sub._processing_loop()
    assert sub._sync.state == SyncState.SETUP_IN_PROGRESS


def test_inprocess_worker_defers_paused_recovery_during_hint_gate_and_handles_magicmock_sync():
    frame = _board_frame(140)
    cam = _SeqMetadataCamera([(frame, 1, 10.0)])
    worker = _make_inprocess(cam)
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = []
    worker._paused = True
    worker._sync.update(None, mean_confidence=0.0, board_detected=False, timestamp=9.0)
    worker._hint_gate.begin("tok-1", {(3, 3)}, started_at=9.5)
    assert worker._hint_gate.holds_moves is True

    worker._running = True
    worker._loop()
    # Hint gate deferred recovery
    assert worker._sync.state == SyncState.BOARD_LOST
    assert _events(worker) == []

    # Unspec'd MagicMock _sync with state.value == "board_lost" must coerce recover_while_paused result to []
    cam2 = _SeqMetadataCamera([(frame, 2, 11.0)])
    worker2 = _make_inprocess(cam2)
    worker2._warp_frame = lambda img: (img, True)
    worker2._detector.detect.return_value = []
    worker2._paused = True
    mock_sync = MagicMock()
    mock_sync.state.value = "board_lost"
    worker2._sync = mock_sync

    worker2._running = True
    worker2._loop()
    mock_sync.recover_while_paused.assert_called_once()
    assert _events(worker2) == []


def test_legacy_worker_recovers_board_lost_and_degraded_while_paused():
    board_5, dets_5 = _stones_board(5)
    frame = _board_frame(140)

    # BOARD_LOST recovery while paused
    cam = _SeqIdentifiedCamera([(frame, 1, 10.0)])
    sub = _make_subprocess(cam)
    sub._board_finder.find_focus.return_value = (frame, True)
    sub._detector.detect.return_value = dets_5
    sub._expected_np = board_5.copy()
    sub._sync.set_expected_board(board_5, expected_node_id=20)
    sub._sync.update(board_5.copy(), mean_confidence=0.95, timestamp=9.0)
    sub._sync.update(None, mean_confidence=0.0, board_detected=False, timestamp=9.5)
    sub._paused = True

    sub._running = True
    sub._processing_loop()
    evts = _events(sub)
    types = [e["type"] for e in evts if isinstance(e, dict)]
    assert "board_reacquired" in types
    assert "illegal_change" not in types
    assert not any(isinstance(e, ConfirmedMove) for e in evts)
    assert sub._sync.state == SyncState.SYNCED
    assert sub._frame_unusable_reason == "paused"
    assert sub._last_detected_board is not None
    assert np.array_equal(np.array(sub._last_detected_board), board_5)

    # DEGRADED recovery while paused (with 0s exit hysteresis for deterministic test)
    cam2 = _SeqIdentifiedCamera([(frame, 2, 20.0), (frame, 3, 21.0)])
    sub2 = _make_subprocess(cam2)
    sub2._board_finder.find_focus.return_value = (frame, True)
    sub2._detector.detect.return_value = dets_5
    sub2._expected_np = board_5.copy()
    sub2._sync._degraded_exit_seconds = 0.0
    sub2._sync.set_expected_board(board_5, expected_node_id=20)
    sub2._sync._state = SyncState.DEGRADED
    sub2._paused = True

    sub2._running = True
    sub2._processing_loop()
    assert sub2._sync.state == SyncState.SYNCED
    types2 = [e["type"] for e in _events(sub2) if isinstance(e, dict)]
    assert "synced" in types2
    assert sub2._last_detected_board is not None

    # not board_detected branch resets _degraded_recovery_start while paused
    cam3 = _SeqIdentifiedCamera([(frame, 4, 30.0)])
    sub3 = _make_subprocess(cam3)
    sub3._board_finder.find_focus.return_value = (None, False)
    sub3._sync._state = SyncState.DEGRADED
    sub3._sync._degraded_recovery_start = 28.0
    sub3._paused = True
    sub3._running = True
    sub3._processing_loop()
    assert sub3._sync.state == SyncState.DEGRADED
    assert sub3._sync._degraded_recovery_start is None


def test_end_to_end_orchestrator_unpauses_after_paused_board_lost_recovery():
    """PhysicalPlayOrchestrator with PAUSE_REASON_LAG unpauses once paused worker recovers from BOARD_LOST."""
    # Move 114: White plays at vision (1, 3) -> col=3, gtp_row=19-1-1=17
    base_board = _empty()
    base_board[3, 3] = BLACK
    expected_board = base_board.copy()
    expected_board[1, 3] = WHITE

    stones_114 = [
        ["B", [3, 15], None, 1],  # vision (3, 3)
        ["W", [3, 17], None, 2],  # vision (1, 3)
    ]

    frame = _board_frame(140)
    # Two frames:
    # Frame 1: board still missing (1, 3)W while BOARD_LOST + PAUSED -> recovers to SYNCED & publishes base_board
    # Frame 2: user places (1, 3)W while PAUSED -> publishes expected_board
    dets_frame1 = [_det(3, 3, 0, conf=0.95)]
    dets_frame2 = [_det(3, 3, 0, conf=0.95), _det(1, 3, 1, conf=0.95)]

    class _AdapterVisionBridge:
        def __init__(self, worker):
            self.worker = worker
            self.pause_calls = 0
            self.resume_calls = 0

        def get_detected_board(self):
            return self.worker.get_status().detected_board

        def set_expected_from_stones(self, stones, board_size=19, *, expected_node_id=None):
            from katrain.vision.sync import game_state_stones_to_board

            mat = game_state_stones_to_board(stones, board_size=board_size)
            self.worker._expected_np = mat.copy()
            self.worker._sync.set_expected_board(mat, expected_node_id=expected_node_id)

        def pause_detection(self):
            self.pause_calls += 1
            self.worker._paused = True

        def resume_detection(self):
            self.resume_calls += 1
            self.worker._paused = False

        def set_lit_points(self, points, *, mask_points=None):
            pass

    class _FakeLed:
        def __init__(self):
            self.calls = []

        def set_points(self, points, *, strict=False):
            self.calls.append(("set_points", points))
            return {"ok": True}

        def clear(self, *, strict=False):
            self.calls.append(("clear",))
            return {"ok": True}

    class _FakeMgr:
        def broadcast_to_session(self, sid, payload):
            pass

    cam1 = _SeqMetadataCamera([(frame, 1, 10.0)])
    worker = _make_inprocess(cam1)
    worker._warp_frame = lambda img: (img, True)
    worker._detector.detect.return_value = dets_frame1

    # Sync baseline at base_board, publish it, then AI move 114 arrives -> orchestrator lights (1, 3)
    # and pauses detection with PAUSE_REASON_LAG. Then transient BOARD_LOST hits (detected_board=None).
    worker._expected_np = base_board.copy()
    worker._sync.set_expected_board(base_board, expected_node_id=113)
    worker._sync.update(base_board.copy(), mean_confidence=0.95, timestamp=9.0)
    worker._frame_usable = True
    worker._publish_status(base_board)

    vision_bridge = _AdapterVisionBridge(worker)
    led = _FakeLed()
    orch = PhysicalPlayOrchestrator(
        config=PhysicalPlayConfig(),
        led=led,
        vision=vision_bridge,
        session_manager=_FakeMgr(),
        touch_led_activity=lambda: None,
        clock=lambda: 10.0,
    )
    orch._session_id = "s-114"

    # AI plays White at (1, 3): orchestrator pushes expected, sees (1, 3) missing,
    # lights (1, 3), and pauses detection with PAUSE_REASON_LAG.
    orch.on_game_state(
        {
            "stones": stones_114,
            "board_size": [19, 19],
            "end_result": None,
            "current_node_id": 114,
        }
    )
    orch._tick_once()
    assert PhysicalPlayOrchestrator.PAUSE_REASON_LAG in orch._pause_reasons
    assert worker._paused is True
    assert led.calls[-1] == ("set_points", [{"row": 1, "col": 3, "color": "white"}])

    # Transient BOARD_LOST leaves sync in BOARD_LOST and detected_board=None while PAUSED (the Move 114 deadlock).
    worker._sync.update(None, mean_confidence=0.0, board_detected=False, timestamp=9.5)
    worker._frame_usable = False
    worker._frame_unusable_reason = "board_lost"
    worker._publish_status(None)
    assert worker._sync.state == SyncState.BOARD_LOST
    assert vision_bridge.get_detected_board() is None

    # Frame 1 arrives while PAUSED & BOARD_LOST: worker recovers from BOARD_LOST and publishes base_board.
    worker._running = True
    worker._loop()
    assert worker._sync.state == SyncState.SYNCED
    assert worker.get_status().detected_board is not None

    # User places (1, 3)W -> 2 consecutive frames clear BoardStateExtractor voting and publish expected_board while paused.
    cam2 = _SeqMetadataCamera([(frame, 2, 11.0), (frame, 3, 12.0)])
    cam2.worker = worker
    worker._camera = cam2
    worker._detector.detect.return_value = dets_frame2
    worker._running = True
    worker._loop()
    assert np.array_equal(np.array(worker.get_status().detected_board), expected_board)

    # Orchestrator ticks: sees caught-up board, turns off (1, 3) LED, clears PAUSE_REASON_LAG, calls resume_detection().
    orch._tick_once()
    assert PhysicalPlayOrchestrator.PAUSE_REASON_LAG not in orch._pause_reasons
    assert orch.board_caught_up is True
    assert led.calls[-1] == ("clear",)
    assert vision_bridge.resume_calls == 1
    assert worker._paused is False
