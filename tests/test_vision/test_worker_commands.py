"""PAUSE/RESUME/SET_LIT_POINTS must be handled by BOTH dispatchers (SET_GEOMETRY 前车之鉴)."""

import queue
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from katrain.vision.board_state import BLACK, EMPTY
from katrain.vision.config_service import VisionServiceConfig
from katrain.vision.ipc import CommandType, ConfirmedMove, WorkerCommand, WorkerStatus
from katrain.vision.service import VisionService

# Seed for `_observation_seq` in every harness that drives a confirmation. It is NON-ZERO
# and distinctive on purpose. `WorkerStatus.observation_seq` and `ConfirmedMove.observation_seq`
# both default to 0 and the counter starts at 0, so with a zero seed the value under test,
# the field default and the counter are all the same number — any assertion that happens to
# compare two of them reads `0 == 0` and is green against a worker that never stamps, never
# publishes and never increments.
#
# Measured, not assumed (see the mutation lines in the tests below): of the four one-line
# breaks this file now pins, three are caught either way, because the assertions compare
# against a LITERAL expected value (SEEDED_OBSERVATION_SEQ + 1) rather than against the live
# counter. The one that needs the non-zero seed is a CONSTANT stamp: with
# `observation_seq=1` hard-coded on the emitted ConfirmedMove the whole suite stays green at
# seed 0 (682 passed) and turns red at seed 7. Both halves of that — the literal expectation
# and the distinctive seed — are load-bearing; neither alone covers the four.
SEEDED_OBSERVATION_SEQ = 7


def test_vision_service_expected_board_command_carries_node_id():
    service = VisionService(VisionServiceConfig())
    service._worker = MagicMock()
    board = np.zeros((19, 19), dtype=int)

    service.set_expected_from_stones([], expected_node_id=77)

    command = service._worker.send_command.call_args.args[0]
    assert command.action == CommandType.SET_EXPECTED_BOARD
    assert command.data == {"board": board.tolist(), "expected_node_id": 77}


def test_vision_service_reports_guidance_lamps_without_masking_the_move_target():
    service = VisionService(VisionServiceConfig())
    service._worker = MagicMock()

    service.set_lit_points([(3, 16), (6, 7)], mask_points=[(6, 7)])

    command = service._worker.send_command.call_args.args[0]
    assert command.action == CommandType.SET_LIT_POINTS
    assert command.data == {"points": [[3, 16], [6, 7]], "mask_points": [[6, 7]]}


def test_board_observation_reads_the_worker_rather_than_the_cached_status():
    """The third module L0a spans: the service must PULL before it answers.

    `_latest_status` is only refreshed by whoever last touched some other status
    property, so it can be arbitrarily old — the C2 stale-cache bug. Answering L0a's
    "is the stone still there?" from that cache re-decides the question on the reading
    that confirmed the move, which can never be strictly newer than the move's own
    stamp: the guard goes permanently inert with nothing else changing.

    Mutation-proven: dropping `self.refresh_status()` from `get_board_observation`
    returns the stale (3, empty) pair -> `assert seq == 9` fails.
    """
    service = VisionService(VisionServiceConfig())
    service._worker = MagicMock()
    service._latest_status = WorkerStatus(detected_board=np.zeros((19, 19), dtype=int).tolist(), observation_seq=3)
    fresh = np.zeros((19, 19), dtype=int)
    fresh[3][3] = BLACK
    service._worker.get_status.return_value = WorkerStatus(detected_board=fresh.tolist(), observation_seq=9)

    board, seq = service.get_board_observation()

    assert seq == 9
    assert board[3][3] == BLACK


def _assert_unchanged_expected_board_still_forwards_node_id(worker):
    board = np.zeros((19, 19), dtype=int)
    worker._sync = MagicMock()
    worker._move_detector = MagicMock()
    worker._move_detector.prev_board = board.copy()
    worker._expected_np = board.copy()
    worker._cmd_queue.put(
        WorkerCommand(
            action=CommandType.SET_EXPECTED_BOARD,
            data={"board": board.tolist(), "expected_node_id": 77},
        )
    )

    worker._drain_or_process()

    worker._sync.set_expected_board.assert_called_once()
    forwarded_board = worker._sync.set_expected_board.call_args.args[0]
    assert np.array_equal(forwarded_board, board)
    assert worker._sync.set_expected_board.call_args.kwargs == {"expected_node_id": 77}
    worker._move_detector.force_sync.assert_not_called()


def _assert_unbind_clears_cell_reputation(worker_obj):
    """UNBIND must clear per-cell suspicion — asserted for BOTH dispatchers, in parity.

    `reset_suspicion()` itself is pinned in test_move_detector.py; this is its ONLY
    production call site, and until now nothing said so. Deleting the line left the
    whole suite green. A session that inherits the previous game's reputation makes
    cells charged by a board that has since been re-laid demand SUSPECT_CONFIDENCE_BONUS
    extra confidence — bounded (a confirmation tap, never a lost move), but it is the
    one lever that lets a cell start over, and the counter only ever goes up otherwise.
    """
    worker_obj._move_detector = MagicMock()
    worker_obj._cmd_queue.put(WorkerCommand(action=CommandType.UNBIND))

    worker_obj._drain_or_process()

    worker_obj._move_detector.reset_suspicion.assert_called_once_with()


def _drain_with(worker_obj):
    worker_obj._cmd_queue.put(WorkerCommand(action=CommandType.PAUSE_DETECTION))
    worker_obj._drain_or_process()
    assert worker_obj._paused is True
    worker_obj._cmd_queue.put(WorkerCommand(action=CommandType.SET_LIT_POINTS, data={"points": [[3, 3], [5, 5]]}))
    worker_obj._drain_or_process()
    assert worker_obj._lit_points == {(3, 3), (5, 5)}
    worker_obj._cmd_queue.put(
        WorkerCommand(
            action=CommandType.SET_LIT_POINTS,
            data={"points": [[3, 16], [6, 7]], "mask_points": [[6, 7]]},
        )
    )
    worker_obj._drain_or_process()
    assert worker_obj._lit_points == {(3, 16), (6, 7)}
    assert worker_obj._masked_lit_points == {(6, 7)}
    worker_obj._cmd_queue.put(WorkerCommand(action=CommandType.RESUME_DETECTION))
    worker_obj._drain_or_process()
    assert worker_obj._paused is False


class TestInProcessDispatcher:
    def test_pause_lit_resume(self):
        from katrain.vision.worker_inprocess import InProcessAdapter

        # StoneDetector.__init__ eagerly loads a model (ultralytics/onnx backend); patch it out
        # so construction doesn't require the ultralytics package or a real model file — same
        # pattern as tests/test_vision/test_shared_camera.py.
        with patch("katrain.vision.worker_inprocess.StoneDetector"):
            w = InProcessAdapter({"board_size": 19}, camera=None)
        w._drain_or_process = w._drain_commands
        _drain_with(w)

    def test_guidance_lamp_does_not_mask_a_new_stone(self):
        camera = _OneFrameCamera()
        worker = _inprocess_worker(camera)
        camera.worker = worker
        worker._running = True
        worker._config["capture_fps"] = 100000
        worker._motion_is_stable = MagicMock(return_value=True)
        worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
        worker._averager = MagicMock()
        worker._averager.add.side_effect = lambda frame: frame
        worker._detector.detect.return_value = []
        extractor = MagicMock()
        extractor.drop_shadow_boxes.return_value = []
        extractor.detections_to_board.return_value = np.zeros((19, 19), dtype=int)
        worker._active_extractor = MagicMock(return_value=extractor)
        worker._maybe_send_preview = MagicMock()
        worker._expected_np = np.zeros((19, 19), dtype=int)
        worker._cmd_queue.put(
            WorkerCommand(
                action=CommandType.SET_LIT_POINTS,
                data={"points": [[3, 16], [6, 7]], "mask_points": [[6, 7]]},
            )
        )

        worker._loop()

        assert extractor.detections_to_board.call_args.kwargs["masked_cells"] == {(6, 7)}

    def test_unchanged_board_still_forwards_expected_node_id(self):
        w = _inprocess_worker()
        w._drain_or_process = w._drain_commands

        _assert_unchanged_expected_board_still_forwards_node_id(w)

    def test_unbind_clears_cell_reputation(self):
        w = _inprocess_worker()
        w._drain_or_process = w._drain_commands

        _assert_unbind_clears_cell_reputation(w)


def _inprocess_worker(camera=None):
    from katrain.vision.worker_inprocess import InProcessAdapter

    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        adapter = InProcessAdapter({"board_size": 19}, camera=camera)
    # 这些用例测「处理一帧时做什么」,前提是有人要画面。没人要时整条循环不读帧(见
    # test_vision_idle.py)——而这里好几条靠 read_frame 里置 `_running = False` 才退出循环,
    # 门关着就永远等不到那次调用,挂死而不是变红。所以显式把门打开。
    adapter.needs_frames = lambda: True
    return adapter


def _geometry(source_width=600, source_height=400):
    return SimpleNamespace(
        corners=[(120, 80), (480, 80), (480, 320), (120, 320)],
        source_width=source_width,
        source_height=source_height,
        M=np.eye(3),
        out_size=1000,
    )


class _OneFrameCamera:
    is_connected = True

    def __init__(self):
        self.worker = None

    def read_frame(self):
        self.worker._running = False
        return np.zeros((10, 10, 3), dtype=np.uint8)


def _configure_confirmation_probe(worker, *, peak, count):
    board = np.zeros((19, 19), dtype=int)
    board[3][3] = BLACK
    extractor = MagicMock()
    extractor.detections_to_board.return_value = board
    extractor.cell_confidences.return_value = {} if peak is None else {(3, 3): peak}
    worker._move_detector = MagicMock()
    worker._move_detector.pending_move = (3, 3, BLACK)
    worker._move_detector.count = count
    worker._move_detector.consistency_frames = 5
    worker._move_detector.detect_new_move.return_value = (3, 3, BLACK)
    # A bare MagicMock() is truthy, so an unset is_suspect(...) silently ran every
    # existing case through the SUSPECT branch (gate 0.55+0.25 here) instead of the
    # plain gate it claimed to test — fix round 1, see test_worker_commands.py review.
    worker._move_detector.is_suspect.return_value = False
    worker._conf_peak = MagicMock()
    worker._conf_peak.peak_for.return_value = peak
    worker._conf_peak.gate_confidence.return_value = 0.0 if peak is None else peak
    worker._fast_confirm_frames = 3
    worker._fast_confirm_confidence = 0.70
    worker._ambiguous_confidence = 0.55
    worker._prev_conf_map = {}
    worker._ambig_last_emit = {}
    worker._bound = True
    worker._monitor = False
    worker._paused = False
    worker._move_armed = False
    worker._lit_points = set()
    worker._expected_np = None
    worker._prev_observed_board = None
    worker._last_stable_board = None
    worker._event_queue = queue.Queue()
    worker._promoter = MagicMock()
    worker._sync = MagicMock()
    worker._sync.state = SimpleNamespace(value="synced")
    worker._sync.update.return_value = []
    worker._observation_seq = SEEDED_OBSERVATION_SEQ
    return extractor


def _assert_confirmation_carries_the_published_observation(emitted, published):
    """L0a's PRODUCER contract, asserted in one place so the two workers cannot drift.

    L0a (server.py `_handle_confirmed_move`) cancels an irreversible submission only when
    it holds a board reading from an observation STRICTLY NEWER than the one that confirmed
    the move. The server half of that comparison is well covered; this is the half that
    produces its two operands, and it spans three separate lines per worker — the counter
    bump, the stamp on the emitted ConfirmedMove, and the counter published on WorkerStatus.
    Dropping any one of them leaves the check structurally intact but permanently inert:
    an unstamped move (seq 0) is skipped by design, and a status frozen at 0 is never
    "newer" than anything.

    Two assertions, because one alone is blind to half the ways this can break:
      * the emitted stamp must be the SEEDED value + 1 — an equality against the published
        value alone still passes when the counter never increments (both read the seed);
      * the status published on the SAME frame must name that same observation — the
        emitted stamp alone still passes when WorkerStatus publishes a constant.
    """
    assert isinstance(emitted, ConfirmedMove)
    assert emitted.observation_seq == SEEDED_OBSERVATION_SEQ + 1
    assert published.observation_seq == emitted.observation_seq


@pytest.mark.parametrize(
    ("peak", "count", "expected_required", "expected_log"),
    [
        (0.80, 2, 3, "required_frames=3 observed_frames=3"),
        # The gate value (0.55) is named here on purpose, not just the frame counts: it
        # pins _configure_confirmation_probe's `is_suspect.return_value = False` default.
        # A bare MagicMock() is truthy, so if that line is ever dropped this case would
        # silently start running the suspect branch (gate 0.55+0.25=0.80) instead — see
        # test_..._suspect_cell_routes_to_ambiguous_card_not_autoplay's docstring.
        (None, 4, None, "peak conf 0.00 < 0.55 — ambiguous prompt; required_frames=5 observed_frames=5"),
    ],
)
def test_inprocess_confirmation_diagnostic_reports_selected_path(peak, count, expected_required, expected_log, caplog):
    camera = _OneFrameCamera()
    worker = _inprocess_worker(camera)
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=peak, count=count)
    worker._running = True
    worker._config["capture_fps"] = 100000
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
    worker._averager = MagicMock()
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._active_extractor = MagicMock(return_value=extractor)
    worker._maybe_send_preview = MagicMock()

    with caplog.at_level("INFO"):
        worker._loop()

    assert worker._move_detector.detect_new_move.call_args.kwargs["required_frames"] == expected_required
    assert any(expected_log in record.message for record in caplog.records)


@pytest.mark.parametrize(
    ("is_suspect", "expected_log_fragment", "expect_confirmed"),
    [
        # 0.42 (device gate) + 0.25 (SUSPECT_CONFIDENCE_BONUS) = 0.67 > peak 0.57 -> routed to card.
        (True, "peak conf 0.57 < 0.67", False),
        # Not suspect: the device gate alone (0.42) is below peak 0.57 -> auto-plays.
        (False, "move confirmed", True),
    ],
)
def test_inprocess_suspect_cell_routes_to_ambiguous_card_not_autoplay(
    is_suspect, expected_log_fragment, expect_confirmed, caplog
):
    """Fix round 1: is_suspect() must change ONLY the ambiguous routing gate, never the
    confirmation frame count. Regression harness for the bug this replaces: with
    is_suspect left as a bare MagicMock (truthy), both cases below would silently run
    the SUSPECT branch regardless of the parametrized value."""
    camera = _OneFrameCamera()
    worker = _inprocess_worker(camera)
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=0.57, count=5)
    worker._ambiguous_confidence = 0.42
    worker._move_detector.is_suspect.return_value = is_suspect
    worker._running = True
    worker._config["capture_fps"] = 100000
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
    worker._averager = MagicMock()
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._active_extractor = MagicMock(return_value=extractor)
    worker._maybe_send_preview = MagicMock()

    with caplog.at_level("INFO"):
        worker._loop()

    assert any(expected_log_fragment in record.message for record in caplog.records)
    event = worker._event_queue.get_nowait()
    if expect_confirmed:
        assert isinstance(event, ConfirmedMove)
        assert (event.row, event.col, event.color) == (3, 3, BLACK)
        # D4's SURVIVING veto: the auto-played confirmations are never charged. That
        # veto's harm ("score runs away, the cell can never get back in") was true of a
        # penalty that gated detect_new_move's return; it is not true of a penalty that
        # only raises the routing gate, whose else-branch is the card. But an auto-played
        # confirmation is by definition one the caller was willing to play, so there is
        # nothing to charge it for.
        worker._move_detector.charge_carded_confirmation.assert_not_called()
    else:
        assert event["type"] == "ambiguous_stone"
        assert event["data"]["row"] == 3 and event["data"]["col"] == 3
        worker._move_detector.charge_carded_confirmation.assert_called_once_with(3, 3)


def test_inprocess_confirmed_move_is_stamped_with_the_observation_it_publishes():
    """L0a producer half, in-process worker. See
    `_assert_confirmation_carries_the_published_observation` for what is being pinned.

    Mutation-proven (each reverted immediately):
      * drop `observation_seq=self._observation_seq` from the emitted ConfirmedMove
        -> `assert emitted.observation_seq == 8` (got 0)
      * drop `self._observation_seq += 1`
        -> `assert emitted.observation_seq == 8` (got 7)
      * publish `observation_seq=0` on WorkerStatus
        -> `assert published.observation_seq == emitted.observation_seq` (0 != 8)
      * hard-code `observation_seq=1` on the emitted ConfirmedMove
        -> `assert emitted.observation_seq == 8` (got 1). This is the one that needs
        SEEDED_OBSERVATION_SEQ to be non-zero: at seed 0 the same mutation leaves the
        whole suite green.
    """
    camera = _OneFrameCamera()
    worker = _inprocess_worker(camera)
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=0.80, count=2)
    worker._running = True
    worker._config["capture_fps"] = 100000
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
    worker._averager = MagicMock()
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._active_extractor = MagicMock(return_value=extractor)
    worker._maybe_send_preview = MagicMock()

    worker._loop()

    _assert_confirmation_carries_the_published_observation(worker._event_queue.get_nowait(), worker._status)


class TestInProcessMotionGating:
    def test_motion_mask_without_geometry_is_none(self):
        w = _inprocess_worker()

        assert w._motion_mask(np.zeros((200, 300, 3), dtype=np.uint8)) is None

    def test_geometry_lock_builds_mask_from_lock_corners_and_source_size(self):
        w = _inprocess_worker()
        geometry = _geometry()
        w.set_geometry(geometry)
        w._motion_mask_cache = MagicMock()
        frame = np.zeros((200, 300, 3), dtype=np.uint8)

        w._motion_mask(frame)

        w._motion_mask_cache.get.assert_called_once_with(frame.shape, geometry.corners, (600, 400))

    def test_each_geometry_assignment_invalidates_roi_cache_and_motion_baseline(self):
        w = _inprocess_worker()
        w._motion_mask_cache = MagicMock()
        w._motion_filter = MagicMock()

        w.set_geometry(_geometry())
        w.set_geometry(None)

        assert w._geometry is None
        assert w._motion_mask_cache.invalidate.call_count == 2
        assert w._motion_filter.reset.call_count == 2

    def test_unbind_resets_motion_history(self):
        w = _inprocess_worker()
        w._motion_filter = MagicMock()
        w._cmd_queue.put(WorkerCommand(action=CommandType.UNBIND))

        w._drain_commands()

        w._motion_filter.reset.assert_called_once_with()

    def test_reset_sync_keeps_motion_history_and_roi_cache(self):
        w = _inprocess_worker()
        w._motion_filter = MagicMock()
        w._motion_mask_cache = MagicMock()
        w._cmd_queue.put(WorkerCommand(action=CommandType.RESET_SYNC))

        w._drain_commands()

        w._motion_filter.reset.assert_not_called()
        w._motion_mask_cache.invalidate.assert_not_called()

    def test_frame_size_change_rebuilds_mask_and_establishes_fresh_motion_baseline(self):
        w = _inprocess_worker()
        w.set_geometry(_geometry())
        small = np.zeros((200, 300, 3), dtype=np.uint8)
        large = np.ones((400, 600, 3), dtype=np.uint8) * 255

        first_mask = w._motion_mask(small)
        assert w._motion_is_stable(small) is True
        resized_mask = w._motion_mask(large)

        assert resized_mask is not first_mask
        assert w._motion_is_stable(large) is True
        assert w._last_motion_roi_ratio is None
        assert w._last_motion_full_ratio == 0.0

    def test_motion_gate_passes_generated_mask_to_region_filter(self):
        w = _inprocess_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        mask = np.ones((10, 10), dtype=bool)
        w._motion_mask = MagicMock(return_value=mask)
        w._motion_filter = MagicMock()
        w._motion_filter.is_stable_with_regions.return_value = (True, 0.01, 0.02)

        assert w._motion_is_stable(frame) is True

        w._motion_filter.is_stable_with_regions.assert_called_once_with(frame, mask)
        assert w._last_motion_roi_ratio == 0.01
        assert w._last_motion_full_ratio == 0.02

    def test_rejected_motion_resets_averager_and_returns_false(self):
        w = _inprocess_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        w._motion_mask = MagicMock(return_value=None)
        w._motion_filter = MagicMock()
        w._motion_filter.is_stable_with_regions.return_value = (False, None, 0.31)
        w._averager = MagicMock()

        assert w._motion_is_stable(frame) is False
        w._averager.reset.assert_called_once_with()

    def test_rejection_logs_immediately_then_at_most_once_per_five_seconds(self, monkeypatch, caplog):
        w = _inprocess_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        w._motion_mask = MagicMock(return_value=None)
        w._motion_filter = MagicMock()
        w._motion_filter.is_stable_with_regions.return_value = (False, None, 0.31)
        w._averager = MagicMock()
        clock = iter((100.0, 101.0, 106.0))
        monkeypatch.setattr("katrain.vision.worker_inprocess.time.monotonic", lambda: next(clock))

        with caplog.at_level("INFO"):
            w._motion_is_stable(frame)
            w._motion_is_stable(frame)
            w._motion_is_stable(frame)

        assert sum("motion rejected" in record.message for record in caplog.records) == 2

    def test_motion_diagnostic_formats_roi_and_full_or_full_fallback(self):
        w = _inprocess_worker()
        w._last_motion_roi_ratio = 0.125
        w._last_motion_full_ratio = 0.25
        assert w._motion_diagnostic() == "roi:0.125/full:0.250"

        w._last_motion_roi_ratio = None
        assert w._motion_diagnostic() == "full:N/A/full:0.250"

    def test_motion_rejection_skips_all_recognition_work_for_one_loop_iteration(self):
        frame = np.zeros((10, 10, 3), dtype=np.uint8)

        class OneFrameCamera:
            is_connected = True

            def __init__(self):
                self.worker = None

            def read_frame(self):
                self.worker._running = False
                return frame

        camera = OneFrameCamera()
        w = _inprocess_worker(camera)
        camera.worker = w
        w._running = True
        w._motion_filter = MagicMock()
        w._motion_filter.is_stable_with_regions.return_value = (False, None, 0.31)
        w._warp_frame = MagicMock()
        w._detector.detect = MagicMock()
        w._active_extractor = MagicMock()
        w._move_detector.detect_new_move = MagicMock()
        w._averager = MagicMock()
        w._bound = True
        w._sync = MagicMock()
        w._sync.state = SimpleNamespace(value="synced")

        w._loop()

        w._averager.reset.assert_called_once_with()
        w._warp_frame.assert_not_called()
        w._detector.detect.assert_not_called()
        w._active_extractor.assert_not_called()
        w._move_detector.detect_new_move.assert_not_called()
        w._sync.update.assert_not_called()

    def test_camera_dropout_resets_averager_once_without_recognition_work(self):
        class DropoutCamera:
            is_connected = True

            def __init__(self):
                self.worker = None

            def read_frame(self):
                self.worker._running = False
                return None

        camera = DropoutCamera()
        w = _inprocess_worker(camera)
        camera.worker = w
        w._running = True
        w._config["capture_fps"] = 100000
        w._warp_frame = MagicMock()
        w._detector.detect = MagicMock()
        w._active_extractor = MagicMock()
        w._move_detector.detect_new_move = MagicMock()
        w._averager = MagicMock()

        w._loop()

        w._averager.reset.assert_called_once_with()
        w._warp_frame.assert_not_called()
        w._detector.detect.assert_not_called()
        w._active_extractor.assert_not_called()
        w._move_detector.detect_new_move.assert_not_called()

    def test_periodic_stable_log_includes_motion_roi_and_full_ratios(self, caplog):
        frame = np.zeros((10, 10, 3), dtype=np.uint8)

        class OneFrameCamera:
            is_connected = True

            def __init__(self):
                self.worker = None

            def read_frame(self):
                self.worker._running = False
                return frame

        camera = OneFrameCamera()
        w = _inprocess_worker(camera)
        camera.worker = w
        w._running = True
        w._config["capture_fps"] = 100000
        w._frame_count = 29
        w._motion_filter = MagicMock()
        w._motion_filter.is_stable_with_regions.return_value = (True, 0.125, 0.25)
        w._warp_frame = MagicMock(return_value=(frame, True))
        w._averager = MagicMock()
        w._averager.add.return_value = frame
        w._detector.detect.return_value = []
        extractor = MagicMock()
        extractor.detections_to_board.return_value = np.zeros((19, 19), dtype=int)
        w._active_extractor = MagicMock(return_value=extractor)

        with caplog.at_level("INFO"):
            w._loop()

        assert any("motion=roi:0.125/full:0.250" in record.message for record in caplog.records)


class TestSubprocessDispatcher:
    def test_pause_lit_resume(self):
        # NOTE: the brief calls this class "VisionWorker", but the actual class
        # in worker.py that owns _process_commands/__init__ is `_VisionWorkerLoop`
        # (VisionWorkerProcess is only the main-process-side proxy with send_command).
        from katrain.vision.worker import _VisionWorkerLoop

        w = _VisionWorkerLoop.__new__(_VisionWorkerLoop)  # 跳过重 __init__（相机/模型），只测分发器
        w._cmd_queue = queue.Queue()
        w._paused = False
        w._lit_points = set()
        w._running = True
        w._drain_or_process = w._process_commands
        _drain_with(w)

    def test_unchanged_board_still_forwards_expected_node_id(self):
        from katrain.vision.worker import _VisionWorkerLoop

        w = _VisionWorkerLoop.__new__(_VisionWorkerLoop)
        w._cmd_queue = queue.Queue()
        w._running = True
        w._drain_or_process = w._process_commands

        _assert_unchanged_expected_board_still_forwards_node_id(w)

    def test_unbind_clears_cell_reputation(self):
        from katrain.vision.worker import _VisionWorkerLoop

        w = _VisionWorkerLoop.__new__(_VisionWorkerLoop)
        w._cmd_queue = queue.Queue()
        w._running = True
        w._drain_or_process = w._process_commands
        w._reset_motion_region = MagicMock()
        w._averager = MagicMock()
        w._promoter = MagicMock()

        _assert_unbind_clears_cell_reputation(w)


def _subprocess_motion_worker():
    from katrain.vision.gating import HintObservationGate
    from katrain.vision.worker import _VisionWorkerLoop

    w = _VisionWorkerLoop.__new__(_VisionWorkerLoop)
    w._hint_gate = HintObservationGate()
    w._last_hint_status = (None, False)
    w._game_over = False
    w._bound = False
    w._monitor = False
    w._viewer_active = True  # this harness exercises image processing, not demand ownership
    w._binding_epoch = 0
    w._expected_revision = 0
    w._board_locked = False
    w._board_finder = MagicMock()
    w._board_finder.camera_config = None
    w._board_finder.pre_corner_point = [(60, 40), (240, 40), (240, 160), (60, 160)]
    w._motion_mask_cache = MagicMock()
    w._motion_filter = MagicMock()
    w._averager = MagicMock()
    w._last_motion_log = None
    w._last_motion_roi_ratio = None
    w._last_motion_full_ratio = None
    w._observation_seq = SEEDED_OBSERVATION_SEQ
    w._masked_lit_points = set()
    return w


@pytest.mark.parametrize(
    ("peak", "count", "expected_required", "expected_log"),
    [
        (0.80, 2, 3, "required_frames=3 observed_frames=3"),
        # The gate value (0.55) is named here on purpose, not just the frame counts: it
        # pins _configure_confirmation_probe's `is_suspect.return_value = False` default.
        # A bare MagicMock() is truthy, so if that line is ever dropped this case would
        # silently start running the suspect branch (gate 0.55+0.25=0.80) instead — see
        # test_..._suspect_cell_routes_to_ambiguous_card_not_autoplay's docstring.
        (None, 4, None, "peak conf 0.00 < 0.55 — ambiguous prompt; required_frames=5 observed_frames=5"),
    ],
)
def test_subprocess_confirmation_diagnostic_reports_selected_path(peak, count, expected_required, expected_log, caplog):
    worker = _subprocess_motion_worker()
    camera = _OneFrameCamera()
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=peak, count=count)
    worker._running = True
    worker._cmd_queue = queue.Queue()
    worker._camera = camera
    worker._frame_count = 0
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._board_finder.find_focus.return_value = (np.zeros((10, 10, 3), dtype=np.uint8), True)
    worker._config = {"use_clahe": False, "enhance": "none"}
    worker._enhance_mode = "none"
    worker._add_threshold = 0.5
    worker._ae = None
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._overlay_lock = MagicMock()
    worker._overlay = MagicMock()
    worker._state_extractor = extractor
    worker._last_detected_board = None
    worker._consecutive_failures = 0
    worker._maybe_publish_status = MagicMock()

    with caplog.at_level("INFO"):
        worker._processing_loop()

    assert worker._move_detector.detect_new_move.call_args.kwargs["required_frames"] == expected_required
    assert any(expected_log in record.message for record in caplog.records)


@pytest.mark.parametrize(
    ("is_suspect", "expected_log_fragment", "expect_confirmed"),
    [
        # 0.42 (device gate) + 0.25 (SUSPECT_CONFIDENCE_BONUS) = 0.67 > peak 0.57 -> routed to card.
        (True, "peak conf 0.57 < 0.67", False),
        # Not suspect: the device gate alone (0.42) is below peak 0.57 -> auto-plays.
        (False, "move confirmed", True),
    ],
)
def test_subprocess_suspect_cell_routes_to_ambiguous_card_not_autoplay(
    is_suspect, expected_log_fragment, expect_confirmed, caplog
):
    """Mirror of test_inprocess_suspect_cell_routes_to_ambiguous_card_not_autoplay for
    the SBC subprocess path (worker.py) — worker parity, fix round 1."""
    worker = _subprocess_motion_worker()
    camera = _OneFrameCamera()
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=0.57, count=5)
    worker._ambiguous_confidence = 0.42
    worker._move_detector.is_suspect.return_value = is_suspect
    worker._running = True
    worker._cmd_queue = queue.Queue()
    worker._camera = camera
    worker._frame_count = 0
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._board_finder.find_focus.return_value = (np.zeros((10, 10, 3), dtype=np.uint8), True)
    worker._config = {"use_clahe": False, "enhance": "none"}
    worker._enhance_mode = "none"
    worker._add_threshold = 0.5
    worker._ae = None
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._overlay_lock = MagicMock()
    worker._overlay = MagicMock()
    worker._state_extractor = extractor
    worker._last_detected_board = None
    worker._consecutive_failures = 0
    worker._maybe_publish_status = MagicMock()

    with caplog.at_level("INFO"):
        worker._processing_loop()

    assert any(expected_log_fragment in record.message for record in caplog.records)
    event = worker._event_queue.get_nowait()
    if expect_confirmed:
        assert isinstance(event, ConfirmedMove)
        assert (event.row, event.col, event.color) == (3, 3, BLACK)
        # D4's SURVIVING veto: the auto-played confirmations are never charged. That
        # veto's harm ("score runs away, the cell can never get back in") was true of a
        # penalty that gated detect_new_move's return; it is not true of a penalty that
        # only raises the routing gate, whose else-branch is the card. But an auto-played
        # confirmation is by definition one the caller was willing to play, so there is
        # nothing to charge it for.
        worker._move_detector.charge_carded_confirmation.assert_not_called()
    else:
        assert event["type"] == "ambiguous_stone"
        assert event["data"]["row"] == 3 and event["data"]["col"] == 3
        worker._move_detector.charge_carded_confirmation.assert_called_once_with(3, 3)


def test_subprocess_confirmed_move_is_stamped_with_the_observation_it_publishes():
    """L0a producer half, subprocess (SBC) worker — parity mirror of the in-process test.

    `_maybe_publish_status` is deliberately NOT mocked here (every other test in this file
    stubs it out): the published WorkerStatus is one of the two operands under test, and
    this worker is the one whose 1 Hz publish rate is the reason the sequence number
    exists at all.

    Mutation-proven (each reverted immediately):
      * drop `observation_seq=self._observation_seq` from the emitted ConfirmedMove
        -> `assert emitted.observation_seq == 8` (got 0)
      * drop `self._observation_seq += 1`
        -> `assert emitted.observation_seq == 8` (got 7)
      * publish `observation_seq=0` on WorkerStatus
        -> `assert published.observation_seq == emitted.observation_seq` (0 != 8)
    """
    worker = _subprocess_motion_worker()
    camera = _OneFrameCamera()
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=0.80, count=2)
    worker._running = True
    worker._cmd_queue = queue.Queue()
    worker._camera = camera
    worker._frame_count = 0
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._board_finder.find_focus.return_value = (np.zeros((10, 10, 3), dtype=np.uint8), True)
    worker._config = {"use_clahe": False, "enhance": "none"}
    worker._enhance_mode = "none"
    worker._add_threshold = 0.5
    worker._ae = None
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._overlay_lock = MagicMock()
    worker._overlay = MagicMock()
    worker._state_extractor = extractor
    worker._last_detected_board = None
    worker._consecutive_failures = 0
    worker._status_queue = queue.Queue()
    worker._last_status_time = 0.0
    worker._last_motion_at = None

    worker._processing_loop()

    _assert_confirmation_carries_the_published_observation(
        worker._event_queue.get_nowait(), worker._status_queue.get_nowait()
    )


class TestSubprocessMotionGating:
    def test_unlocked_worker_uses_full_frame_fallback(self):
        w = _subprocess_motion_worker()
        frame = np.zeros((200, 300, 3), dtype=np.uint8)

        assert w._motion_mask(frame) is None
        w._motion_mask_cache.get.assert_not_called()

    def test_locked_uncalibrated_worker_builds_mask_from_raw_corners(self):
        w = _subprocess_motion_worker()
        w._board_locked = True
        frame = np.zeros((200, 300, 3), dtype=np.uint8)

        w._motion_mask(frame)

        w._motion_mask_cache.get.assert_called_once_with(frame.shape, w._board_finder.pre_corner_point, (None, None))

    def test_locked_calibrated_worker_uses_full_frame_fallback(self):
        w = _subprocess_motion_worker()
        w._board_locked = True
        w._board_finder.camera_config = SimpleNamespace(is_calibrated=True)
        frame = np.zeros((200, 300, 3), dtype=np.uint8)

        assert w._motion_mask(frame) is None
        w._motion_mask_cache.get.assert_not_called()

    def test_full_frame_fallback_is_passed_to_hybrid_filter(self):
        w = _subprocess_motion_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        w._motion_filter.is_stable_with_regions.return_value = (True, None, 0.02)

        assert w._motion_is_stable(frame) is True

        w._motion_filter.is_stable_with_regions.assert_called_once_with(frame, None)
        assert w._last_motion_roi_ratio is None
        assert w._last_motion_full_ratio == 0.02

    def test_motion_gate_passes_generated_mask_and_rejection_resets_average(self):
        w = _subprocess_motion_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        mask = np.ones((10, 10), dtype=bool)
        w._motion_mask = MagicMock(return_value=mask)
        w._motion_filter.is_stable_with_regions.return_value = (False, 0.06, 0.10)

        assert w._motion_is_stable(frame) is False

        w._motion_filter.is_stable_with_regions.assert_called_once_with(frame, mask)
        w._averager.reset.assert_called_once_with()
        assert w._last_motion_roi_ratio == 0.06
        assert w._last_motion_full_ratio == 0.10

    def test_rejection_logs_immediately_then_at_most_once_per_five_seconds(self, monkeypatch, caplog):
        w = _subprocess_motion_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)
        w._motion_filter.is_stable_with_regions.return_value = (False, None, 0.31)
        clock = iter((100.0, 101.0, 106.0))
        monkeypatch.setattr("katrain.vision.worker.time.monotonic", lambda: next(clock))

        with caplog.at_level("INFO"):
            w._motion_is_stable(frame)
            w._motion_is_stable(frame)
            w._motion_is_stable(frame)

        assert sum("motion rejected" in record.message for record in caplog.records) == 2

    def test_motion_diagnostic_formats_roi_and_full_or_full_fallback(self):
        w = _subprocess_motion_worker()
        w._last_motion_roi_ratio = 0.125
        w._last_motion_full_ratio = 0.25
        assert w._motion_diagnostic() == "roi:0.125/full:0.250"

        w._last_motion_roi_ratio = None
        assert w._motion_diagnostic() == "full:N/A/full:0.250"

    @pytest.mark.parametrize(
        ("action", "starts_locked", "ends_locked"),
        [
            (CommandType.CONFIRM_POSE_LOCK, False, True),
            (CommandType.RESET_SYNC, True, False),
            (CommandType.UNBIND, True, True),
        ],
    )
    def test_command_boundary_resets_motion_region(self, action, starts_locked, ends_locked):
        from katrain.vision.sync import SyncStateMachine

        w = _subprocess_motion_worker()
        w._cmd_queue = queue.Queue()
        w._running = True
        w._board_locked = starts_locked
        w._sync = SyncStateMachine()
        w._move_detector = MagicMock()
        w._last_stable_board = None
        w._prev_observed_board = None
        w._prev_conf_map = {}
        w._ambig_last_emit = {}
        w._promoter = MagicMock()
        w._cmd_queue.put(WorkerCommand(action=action))

        w._process_commands()

        assert w._board_locked is ends_locked
        w._motion_mask_cache.invalidate.assert_called_once_with()
        w._motion_filter.reset.assert_called_once_with()

    def test_auto_unlock_resets_motion_region(self):
        w = _subprocess_motion_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)

        class OneFrameCamera:
            is_connected = True

            def read_frame(self):
                w._running = False
                return frame

        w._running = True
        w._camera = OneFrameCamera()
        w._process_commands = MagicMock()
        w._motion_is_stable = MagicMock(return_value=True)
        w._frame_count = 0
        w._board_locked = True
        w._board_finder.last_transform_matrix = None
        w._board_finder.find_focus.return_value = (None, False)
        w._consecutive_failures = 9
        w._config = {"use_clahe": False}
        w._overlay_lock = MagicMock()
        w._overlay = MagicMock()
        w._bound = False
        w._monitor = False
        w._paused = False
        w._move_armed = False
        w._sync = MagicMock()
        w._maybe_publish_status = MagicMock()
        w._reset_motion_region = MagicMock()

        w._processing_loop()

        assert w._board_locked is False
        w._reset_motion_region.assert_called_once_with()
        w._averager.reset.assert_called_once_with()

    def test_motion_rejection_skips_all_recognition_work_for_one_loop_iteration(self):
        w = _subprocess_motion_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)

        class OneFrameCamera:
            is_connected = True

            def read_frame(self):
                w._running = False
                return frame

        w._running = True
        w._camera = OneFrameCamera()
        w._process_commands = MagicMock()
        w._frame_count = 0
        w._motion_is_stable = MagicMock(return_value=False)
        w._board_finder.find_focus = MagicMock()
        w._detector = MagicMock()
        w._state_extractor = MagicMock()
        w._move_detector = MagicMock()
        w._bound = True
        w._monitor = False
        w._paused = False
        w._sync = MagicMock()
        w._maybe_publish_status = MagicMock()

        w._processing_loop()

        w._board_finder.find_focus.assert_not_called()
        w._detector.detect.assert_not_called()
        w._state_extractor.detections_to_board.assert_not_called()
        w._move_detector.detect_new_move.assert_not_called()
        w._sync.update.assert_not_called()

    def test_periodic_stable_log_includes_motion_roi_and_full_ratios(self, caplog):
        w = _subprocess_motion_worker()
        frame = np.zeros((10, 10, 3), dtype=np.uint8)

        class OneFrameCamera:
            is_connected = True

            def read_frame(self):
                w._running = False
                return frame

        w._running = True
        w._camera = OneFrameCamera()
        w._process_commands = MagicMock()
        w._frame_count = 29
        w._motion_is_stable = MagicMock(return_value=True)
        w._last_motion_roi_ratio = 0.125
        w._last_motion_full_ratio = 0.25
        w._board_finder.find_focus.return_value = (frame, True)
        w._config = {"use_clahe": False, "enhance": "none"}
        w._enhance_mode = "none"
        w._add_threshold = 0.5
        w._ae = None
        w._last_bstats = None
        w._averager.add.return_value = frame
        w._detector = MagicMock()
        w._detector.detect.return_value = []
        w._overlay_lock = MagicMock()
        w._overlay = MagicMock()
        w._lit_points = set()
        w._expected_np = None
        w._state_extractor = MagicMock()
        w._state_extractor.detections_to_board.return_value = np.zeros((19, 19), dtype=int)
        w._prev_observed_board = None
        w._last_stable_board = None
        w._last_detected_board = None
        w._bound = False
        w._monitor = False
        w._paused = False
        w._move_armed = False
        w._sync = MagicMock()
        w._maybe_publish_status = MagicMock()
        w._consecutive_failures = 0

        with caplog.at_level("INFO"):
            w._processing_loop()

        assert any("motion=roi:0.125/full:0.250" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# Resync leftover re-injection — must NOT re-fire on BOTH dispatchers (wzceinjdc lens C/A)
# ---------------------------------------------------------------------------


def _post_resync_reinjection_guard(w):
    """After a trust-digital resync, a physical stone still sitting on a just-captured /
    removal-lit point must NOT re-confirm as a move — even though the streaming
    SET_EXPECTED_BOARD force-syncs the detector baseline back to the bare digital board.

    Drives the REAL RESET_SYNC(expected) + SET_EXPECTED_BOARD handlers so the assertions
    pin the actual mechanism: (1) the union baseline holds the leftover at reset, (2) the
    next analysis-stream push clobbers it back to digital-empty (the trap FIX C's transient
    union could not survive), (3) with the removal-lit mask fed to detect_new_move the
    leftover is inert regardless. Regression for the resync re-injection on the SBC path."""
    digital = np.zeros((19, 19), dtype=int)  # (3,3) was just captured -> digital empty
    leftover = digital.copy()
    leftover[3][3] = BLACK  # human's stone not lifted; camera still reads it
    w._last_stable_board = leftover.copy()
    w._lit_points = {(3, 3)}  # blue "remove" lamp burning at the captured point

    # (1) trust-digital resync: sync -> digital, detector -> union(digital, leftover)
    w._cmd_queue.put(WorkerCommand(action=CommandType.RESET_SYNC, data={"expected": digital.tolist()}))
    w._drain_or_process()
    assert w._move_detector.prev_board[3][3] == BLACK  # union kept the leftover at reset

    # (2) streaming analysis re-pushes the (unchanged) digital board ~0.25s later
    w._cmd_queue.put(WorkerCommand(action=CommandType.SET_EXPECTED_BOARD, data={"board": digital.tolist()}))
    w._drain_or_process()
    assert w._move_detector.prev_board[3][3] == EMPTY  # baseline clobbered back to digital (the trap)

    # (3) detection resumes; the loop feeds the leftover board + the removal-lit mask.
    exp = w._expected_np
    masked = {p for p in w._lit_points if exp is None or int(exp[p[0]][p[1]]) == EMPTY}
    for _ in range(8):
        assert w._move_detector.detect_new_move(w._last_stable_board, ignore_cells=masked) is None


class TestResyncReinjectionGuard:
    def test_inprocess_leftover_does_not_reinject(self):
        from katrain.vision.worker_inprocess import InProcessAdapter

        with patch("katrain.vision.worker_inprocess.StoneDetector"):
            w = InProcessAdapter({"board_size": 19}, camera=None)
        w._drain_or_process = w._drain_commands
        _post_resync_reinjection_guard(w)

    def test_subprocess_leftover_does_not_reinject(self):
        from katrain.vision.move_detector import MoveDetector
        from katrain.vision.sync import SyncStateMachine
        from katrain.vision.worker import _VisionWorkerLoop

        w = _VisionWorkerLoop.__new__(_VisionWorkerLoop)  # 跳过重 __init__，只驱动分发器 + 检测器
        w._cmd_queue = queue.Queue()
        w._running = True
        w._board_locked = False
        w._board_finder = MagicMock()
        w._sync = SyncStateMachine()
        w._move_detector = MoveDetector(consistency_frames=3)
        w._expected_np = None
        w._prev_conf_map = {}
        w._ambig_last_emit = {}
        w._motion_mask_cache = MagicMock()
        w._motion_filter = MagicMock()
        w._averager = MagicMock()
        w._promoter = MagicMock()
        w._lit_points = set()
        w._drain_or_process = w._process_commands
        _post_resync_reinjection_guard(w)


class _TwoFrameCamera:
    """Two loop iterations, then stop — one AMBIG_REPROMPT_FRAMES window."""

    is_connected = True

    def __init__(self):
        self.worker = None
        self._reads = 0

    def read_frame(self):
        self._reads += 1
        if self._reads >= 2:
            self.worker._running = False
        return np.zeros((10, 10, 3), dtype=np.uint8)


def _carded_charge_probe(worker):
    """Suspect cell, peak 0.57 < 0.42 + 0.25 = 0.67 -> both frames route to the card."""
    extractor = _configure_confirmation_probe(worker, peak=0.57, count=5)
    worker._ambiguous_confidence = 0.42
    worker._move_detector.is_suspect.return_value = True
    return extractor


def _assert_charged_twice_but_prompted_once(worker):
    charges = worker._move_detector.charge_carded_confirmation.call_args_list
    assert [c.args for c in charges] == [(3, 3), (3, 3)]
    events = []
    while True:
        try:
            events.append(worker._event_queue.get_nowait())
        except queue.Empty:
            break
    prompts = [e for e in events if isinstance(e, dict) and e.get("type") == "ambiguous_stone"]
    assert len(prompts) == 1  # the second event is suppressed by AMBIG_REPROMPT_FRAMES


_CHARGE_TWICE_DOC = """Charge the CELL, not the prompt.

    AMBIG_REPROMPT_FRAMES (40) suppresses the repeat ambiguous_stone EVENT, but every
    suppressed re-confirmation is still evidence that this intersection keeps producing
    moves nobody is willing to play — and on the 2026-09-20 device profile the (18,13)
    phantom re-confirmed roughly every 5 frames while the prompt fired at most once per
    40. Charging the event instead of the cell would throw ~7 of every 8 signals away.

    Mutation proven in a disposable worktree: moving
    `self._move_detector.charge_carded_confirmation(row, col)` inside the
    AMBIG_REPROMPT_FRAMES suppression `if` turns this red (one charge, not two)."""


def test_inprocess_every_carded_confirmation_charges_even_when_the_prompt_is_suppressed():
    camera = _TwoFrameCamera()
    worker = _inprocess_worker(camera)
    camera.worker = worker
    extractor = _carded_charge_probe(worker)
    worker._running = True
    worker._config["capture_fps"] = 100000
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
    worker._averager = MagicMock()
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._active_extractor = MagicMock(return_value=extractor)
    worker._maybe_send_preview = MagicMock()

    worker._loop()

    _assert_charged_twice_but_prompted_once(worker)


test_inprocess_every_carded_confirmation_charges_even_when_the_prompt_is_suppressed.__doc__ = _CHARGE_TWICE_DOC


def test_subprocess_every_carded_confirmation_charges_even_when_the_prompt_is_suppressed():
    worker = _subprocess_motion_worker()
    camera = _TwoFrameCamera()
    camera.worker = worker
    extractor = _carded_charge_probe(worker)
    worker._running = True
    worker._cmd_queue = queue.Queue()
    worker._camera = camera
    worker._frame_count = 0
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._board_finder.find_focus.return_value = (np.zeros((10, 10, 3), dtype=np.uint8), True)
    worker._config = {"use_clahe": False, "enhance": "none"}
    worker._enhance_mode = "none"
    worker._add_threshold = 0.5
    worker._ae = None
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._overlay_lock = MagicMock()
    worker._overlay = MagicMock()
    worker._state_extractor = extractor
    worker._last_detected_board = None
    worker._consecutive_failures = 0
    worker._maybe_publish_status = MagicMock()

    worker._processing_loop()

    _assert_charged_twice_but_prompted_once(worker)


test_subprocess_every_carded_confirmation_charges_even_when_the_prompt_is_suppressed.__doc__ = _CHARGE_TWICE_DOC


_AE_DOC = """Software AE must be muted only on the frame that DECIDES a confirmation.

    Since L1 every changed cell is its own candidate, so the old gate
    (`pending_move is not None`) goes true the moment any cell lights up anywhere and
    with two cells lit never goes false again — measured open 1/200 frames against
    199/200 before L1. ExposureController never even EVALUATES while muted (`_last_eval`
    is set inside update(), which the gate returns before), so exposure freezes outright,
    and the 2026-09-20 session names sunlight as a factor while (18,13) was lit 405 s:
    frozen exposure -> worse image -> more phantom candidate frames -> gate stays shut.

    The mock's `about_to_confirm` is set EXPLICITLY on both branches: a bare MagicMock
    attribute is truthy, which is the trap that made the round-1 is_suspect tests run
    one branch twice.

    Mutations proven in a disposable worktree, each killing a different half:
      - `if self._move_detector.about_to_confirm:` -> `if self._move_detector.pending_move is not None:`
        (the predicate this replaces) -> red on the FIRST half, "Expected 'update' to
        have been called once. Called 0 times." — pending_move is a truthy MagicMock, so
        AE never actuates at all. This is the regression the change exists to fix.
      - the gate REMOVED (`if False:`) -> red on the SECOND half, "Expected 'update' to
        not have been called. Called 1 times."
    Negating the gate instead (`if not ... about_to_confirm:`) also turns it red, but on
    the FIRST assertion, so it does not prove the second half bites — that is why the
    removal mutation is the one recorded here."""


def _assert_ae_actuates_off_the_deciding_frame(worker):
    stats = SimpleNamespace(median=100.0, clip_frac=0.0)

    worker._move_detector.count = 3  # consistency_frames - 2
    worker._move_detector.about_to_confirm = False
    worker._run_ae(stats)
    worker._ae.update.assert_called_once()

    worker._ae.reset_mock()
    worker._ae_advisory = False  # the first call fell to advisory (stub camera has no controls)
    worker._move_detector.count = 4  # consistency_frames - 1
    worker._move_detector.about_to_confirm = True
    worker._run_ae(stats)
    worker._ae.update.assert_not_called()


def _ae_probe(worker):
    worker._ae_advisory = False
    worker._camera = SimpleNamespace()
    worker._ae = MagicMock()
    worker._last_bstats = None
    worker._move_detector = MagicMock()
    worker._move_detector.consistency_frames = 5
    return worker


def test_inprocess_ae_is_muted_only_on_the_frame_that_decides_a_confirmation():
    _assert_ae_actuates_off_the_deciding_frame(_ae_probe(_inprocess_worker()))


test_inprocess_ae_is_muted_only_on_the_frame_that_decides_a_confirmation.__doc__ = _AE_DOC


def test_subprocess_ae_is_muted_only_on_the_frame_that_decides_a_confirmation():
    from katrain.vision.worker import _VisionWorkerLoop

    _assert_ae_actuates_off_the_deciding_frame(_ae_probe(_VisionWorkerLoop.__new__(_VisionWorkerLoop)))


test_subprocess_ae_is_muted_only_on_the_frame_that_decides_a_confirmation.__doc__ = _AE_DOC


_PROMOTER_DOC = """The stuck-stone promoter is the ONLY route a sub-add-confidence real
    stone has to the user, and since L1 the old gate (`pending_move is None`) measured
    "no cell anywhere on the board has an unexpired candidate" — open 1/200 frames with
    two persistently-lit cells, i.e. a permanent mute. That is manufactured F2, and the
    measured 2026-09-20 casualty: the real (2,10) stone logged 0 `move confirmed` all
    day. The promoter's own gate never protected anything per-cell anyway (it keeps only
    cells the stable board reads EMPTY, which is disjoint from the candidate set by
    construction) — it was only ever a "one prompt at a time" mute.

    `about_to_confirm` is set EXPLICITLY on the mock in both cases: a bare MagicMock
    attribute is truthy and would silently test one branch twice.

    Mutations proven in a disposable worktree, each killing a different case:
      - `not self._move_detector.about_to_confirm` -> `self._move_detector.pending_move is None`
        (the predicate this replaces) -> red on the [False-True] case ONLY: pending_move
        is the truthy (3, 3, BLACK), so the promoter never runs. This is the regression
        the change exists to fix.
      - the clause REMOVED (`if move_result is None:`) -> red on the [True-False] case
        ONLY: the promoter runs on the deciding frame.
    Negating the clause turns BOTH cases red, so it does not attribute either one; the
    two one-sided mutations above are what show each case is load-bearing."""


@pytest.mark.parametrize(("about_to_confirm", "expect_promotion"), [(False, True), (True, False)])
def test_inprocess_promoter_runs_unless_a_confirmation_is_one_frame_away(about_to_confirm, expect_promotion):
    camera = _OneFrameCamera()
    worker = _inprocess_worker(camera)
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=0.80, count=2)
    worker._move_detector.detect_new_move.return_value = None
    worker._move_detector.about_to_confirm = about_to_confirm
    worker._promote_stuck_stone = MagicMock()
    worker._running = True
    worker._config["capture_fps"] = 100000
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
    worker._averager = MagicMock()
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._active_extractor = MagicMock(return_value=extractor)
    worker._maybe_send_preview = MagicMock()

    worker._loop()

    assert worker._promote_stuck_stone.called is expect_promotion


test_inprocess_promoter_runs_unless_a_confirmation_is_one_frame_away.__doc__ = _PROMOTER_DOC


@pytest.mark.parametrize(("about_to_confirm", "expect_promotion"), [(False, True), (True, False)])
def test_subprocess_promoter_runs_unless_a_confirmation_is_one_frame_away(about_to_confirm, expect_promotion):
    worker = _subprocess_motion_worker()
    camera = _OneFrameCamera()
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=0.80, count=2)
    worker._move_detector.detect_new_move.return_value = None
    worker._move_detector.about_to_confirm = about_to_confirm
    worker._promote_stuck_stone = MagicMock()
    worker._running = True
    worker._cmd_queue = queue.Queue()
    worker._camera = camera
    worker._frame_count = 0
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._board_finder.find_focus.return_value = (np.zeros((10, 10, 3), dtype=np.uint8), True)
    worker._config = {"use_clahe": False, "enhance": "none"}
    worker._enhance_mode = "none"
    worker._add_threshold = 0.5
    worker._ae = None
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._overlay_lock = MagicMock()
    worker._overlay = MagicMock()
    worker._state_extractor = extractor
    worker._last_detected_board = None
    worker._consecutive_failures = 0
    worker._maybe_publish_status = MagicMock()

    worker._processing_loop()

    assert worker._promote_stuck_stone.called is expect_promotion


test_subprocess_promoter_runs_unless_a_confirmation_is_one_frame_away.__doc__ = _PROMOTER_DOC


def _run_real_detector_confirmation(
    kind, peak, frames, *, binding_epoch=31, expected_revision=4, monitor=False, ranked_hint=False
):
    """The confirmation and sync debounce mature on the SAME fifth frame."""
    from katrain.vision.move_detector import MoveDetector
    from katrain.vision.sync import SyncStateMachine

    camera = _OneFrameCamera()
    worker = _inprocess_worker(camera) if kind == "inprocess" else _subprocess_motion_worker()
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=peak, count=0)
    board = extractor.detections_to_board.return_value
    empty = np.zeros((19, 19), dtype=int)
    worker._move_detector = MoveDetector(consistency_frames=5)
    worker._move_detector.force_sync(empty)
    worker._sync = SyncStateMachine()
    worker._sync.bind()
    worker._sync.confirm_pose_lock()
    worker._expected_np = empty.copy()
    worker._bound = not monitor
    worker._monitor = monitor
    worker._move_armed = monitor
    worker._binding_epoch = binding_epoch
    worker._expected_revision = expected_revision
    worker._running = True
    worker._cmd_queue = queue.Queue()
    worker._frame_count = 0
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._averager = MagicMock()
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    # Voting sees a stable board from frame one; the real detector still counts every frame.
    worker._prev_observed_board = board.copy()
    worker._last_stable_board = board.copy()
    worker._maybe_send_preview = MagicMock()
    worker._promote_stuck_stone = MagicMock()
    worker._maybe_publish_status = MagicMock()
    worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
    worker._active_extractor = MagicMock(return_value=extractor)
    worker._config = {"capture_fps": 100000, "use_clahe": False, "enhance": "none"}
    worker._enhance_mode = "none"
    worker._add_threshold = 0.5
    worker._ae = None
    worker._camera = camera
    worker._overlay_lock = MagicMock()
    worker._overlay = MagicMock()
    worker._state_extractor = extractor
    worker._last_detected_board = None
    worker._consecutive_failures = 0
    if kind == "subprocess":
        worker._board_finder.find_focus.return_value = (np.zeros((10, 10, 3), dtype=np.uint8), True)
    remaining = frames

    def read():
        nonlocal remaining
        remaining -= 1
        if remaining == 0:
            worker._running = False
        return np.zeros((10, 10, 3), dtype=np.uint8)

    camera.read_frame = read
    if ranked_hint:
        offered = (3, 3)
        worker._last_motion_at = None
        worker._cmd_queue.put(
            WorkerCommand(
                CommandType.BEGIN_HINT_LIGHTING,
                {"token": "ranked", "points": [offered], "binding_epoch": binding_epoch, "started_at": 1.0},
            )
        )
        extractor.detections_to_board.side_effect = lambda *args, **kwargs: (
            empty if offered in (kwargs.get("masked_cells") or ()) else board
        )
        samples = iter([(1, 2.0), (2, 3.0), (3, 4.0), (4, 4.9), (5, 5.1), (5, 5.1), (6, 5.2), (7, 5.3)])

        def read_identified():
            seq, timestamp = next(samples)
            if seq == 3:
                assert worker._hint_gate.status == ("ranked", True)
                assert worker._event_queue.empty()
                worker._cmd_queue.put(
                    WorkerCommand(
                        CommandType.FINISH_HINT_LIGHTING,
                        {"token": "ranked", "shown_at": 5.0, "dark": True},
                    )
                )
            if seq == 7:
                worker._running = False
            return np.zeros((10, 10, 3), dtype=np.uint8), seq, timestamp

        camera.read_frame_identified = read_identified
    (worker._loop if kind == "inprocess" else worker._processing_loop)()
    return worker


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
@pytest.mark.parametrize("peak,frames", [(0.68, 5), (0.80, 3)])
def test_real_detector_confirmation_owns_only_its_uncommitted_point(kind, peak, frames):
    worker = _run_real_detector_confirmation(kind, peak, frames)
    events = list(worker._event_queue.queue)
    assert not [e for e in events if isinstance(e, dict) and e["type"] in {"illegal_change", "synced"}]
    confirmed = [e for e in events if isinstance(e, ConfirmedMove)]
    assert len(confirmed) == 1
    assert confirmed[0].binding_epoch == 31
    assert confirmed[0].expected_revision == 4
    assert confirmed[0].observation_seq == SEEDED_OBSERVATION_SEQ + frames
    assert not np.any(worker._sync._expected_board)


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_ranked_hint_stone_confirms_only_from_three_distinct_post_show_frames(kind):
    worker = _run_real_detector_confirmation(kind, 0.8, 3, ranked_hint=True)
    events = list(worker._event_queue.queue)
    pending = [e for e in events if isinstance(e, dict) and e["type"] == "move_pending"]
    confirmed = [e for e in events if isinstance(e, ConfirmedMove)]
    assert len(pending) == len(confirmed) == 1
    assert confirmed[0].observation_seq == SEEDED_OBSERVATION_SEQ + 6


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_dispatchers_release_exact_token_and_reject_old_authority(kind):
    from katrain.vision.sync import SyncStateMachine

    worker = _inprocess_worker() if kind == "inprocess" else _subprocess_motion_worker()
    worker._cmd_queue = queue.Queue()
    worker._sync = SyncStateMachine()
    worker._binding_epoch = 4
    worker._expected_revision = 3
    board = np.zeros((19, 19), dtype=int)
    observed = board.copy()
    observed[3, 3] = 1
    move = ConfirmedMove(3, 3, 1, 19, 4, 3)
    assert worker._sync.claim_confirmed_move(move, observed)
    worker._cmd_queue.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {
                "board": observed.tolist(),
                "binding_epoch": 3,
                "expected_revision": 99,
            },
        )
    )
    worker._cmd_queue.put(WorkerCommand(CommandType.RELEASE_CONFIRMED_MOVE, {"token": (4, 3, 18)}))
    drain = worker._drain_commands if kind == "inprocess" else worker._process_commands
    drain()
    assert worker._sync.has_confirmed_move
    assert not np.any(worker._sync._expected_board)
    worker._cmd_queue.put(WorkerCommand(CommandType.RELEASE_CONFIRMED_MOVE, {"token": move.token}))
    drain()
    assert not worker._sync.has_confirmed_move


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_monitor_confirmation_remains_a_dict_without_single_point_ownership(kind):
    worker = _run_real_detector_confirmation(kind, 0.68, 5, monitor=True)
    events = list(worker._event_queue.queue)
    assert not any(isinstance(event, ConfirmedMove) for event in events)
    assert len([event for event in events if event.get("type") == "move_confirmed"]) == 1
    assert not worker._sync.has_confirmed_move
    worker._cmd_queue.put(WorkerCommand(CommandType.UNBIND))
    (worker._drain_commands if kind == "inprocess" else worker._process_commands)()
    assert worker._binding_epoch == 0 and worker._expected_revision == 0


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_repeated_monitor_mode_is_not_a_new_ownership_lifecycle(kind):
    worker = _run_real_detector_confirmation(kind, 0.68, 5)
    worker._cmd_queue.put(WorkerCommand(CommandType.SET_MONITOR, {"active": False}))
    drain = worker._drain_commands if kind == "inprocess" else worker._process_commands
    drain()
    assert worker._sync.has_confirmed_move
    worker._cmd_queue.put(WorkerCommand(CommandType.SET_MONITOR, {"active": True}))
    drain()
    assert not worker._sync.has_confirmed_move


def test_stale_local_mode_command_cannot_release_current_confirmation():
    worker = _run_real_detector_confirmation("inprocess", 0.68, 5)
    worker._local_mode_generation = 5
    worker._cmd_queue.put(
        WorkerCommand(CommandType.SET_LOCAL_CONFIRMATION_MODE, {"enabled": True, "mode_generation": 4})
    )
    worker._drain_commands()
    assert worker._sync.has_confirmed_move


@pytest.mark.parametrize("inprocess", [True, False])
def test_scoped_expected_command_preserves_b17_token_and_carries_recovery_ack(inprocess):
    from katrain.vision.move_detector import MoveDetector
    from katrain.vision.sync import SyncStateMachine
    from katrain.vision.worker import _VisionWorkerLoop

    if inprocess:
        w = _inprocess_worker()
        drain = w._drain_commands
    else:
        w = _VisionWorkerLoop.__new__(_VisionWorkerLoop)
        w._cmd_queue = queue.Queue()
        w._running = True
        drain = w._process_commands
    expected = np.zeros((19, 19), dtype=int)
    expected[1, 4] = 2  # W E18 already belongs to node16
    physical = expected.copy()
    physical[1, 5] = BLACK  # legitimate next B17 is already physically present
    w._sync = SyncStateMachine()
    w._sync.reset(expected)
    w._sync.set_expected_board(expected, expected_node_id=16)
    w._sync.update(expected)
    w._move_detector = MoveDetector(consistency_frames=3)
    w._move_detector.force_sync(physical)
    w._expected_np = expected.copy()
    w._binding_epoch, w._expected_revision = 1, 1
    move = ConfirmedMove(row=1, col=5, color=BLACK, observation_seq=7, binding_epoch=1, expected_revision=1)
    assert w._sync.claim_confirmed_move(move, physical)
    w._cmd_queue.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {
                "board": expected.tolist(),
                "expected_node_id": 16,
                "binding_epoch": 1,
                "expected_revision": 1,
                "recovery_id": "restore",
                "force_rearm": True,
            },
        )
    )
    drain()
    assert w._sync._confirmed_move is move
    assert w._move_detector.prev_board[1, 5] == EMPTY  # never union-adopt B17
    assert not any(e.data.get("recovery_id") for e in w._sync.update(physical))
    # Ordinary authority publication after accepting B17 retains the recovery identity.
    w._cmd_queue.put(
        WorkerCommand(
            CommandType.SET_EXPECTED_BOARD,
            {
                "board": physical.tolist(),
                "expected_node_id": 17,
                "binding_epoch": 1,
                "expected_revision": 2,
                "recovery_id": "restore",
            },
        )
    )
    drain()
    events = w._sync.update(physical)
    assert any(e.data == {"expected_node_id": 17, "recovery_id": "restore"} for e in events)


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_set_expected_board_unblocks_setup_deadlock_in_monitor_mode(kind):
    from katrain.vision.board_state import WHITE
    from katrain.vision.gating import should_detect_moves
    from katrain.vision.move_detector import MoveDetector
    from katrain.vision.sync import SyncState, SyncStateMachine
    from katrain.vision.worker import _VisionWorkerLoop

    if kind == "inprocess":
        w = _inprocess_worker()
        drain = w._drain_commands
    else:
        w = _VisionWorkerLoop.__new__(_VisionWorkerLoop)
        w._cmd_queue = queue.Queue()
        w._running = True
        w._bound = False
        w._monitor = False
        w._paused = False
        w._move_armed = False
        w._binding_epoch = 0
        w._expected_revision = 0
        w._expected_node_id = None
        w._expected_color = None
        w._expected_np = None
        w._conf_peak = None
        w._clear_conflict_state = lambda: None
        w._clear_suppressed_pending_illegal = lambda: None
        w._maybe_publish_status = lambda force=False: None
        drain = w._process_commands

    w._sync = SyncStateMachine()
    w._sync.bind()
    w._sync.confirm_pose_lock()
    w._move_detector = MoveDetector(consistency_frames=3)
    before = np.zeros((19, 19), dtype=int)
    before[5, 2] = WHITE
    w._expected_np = before.copy()
    w._move_detector.force_sync(before)

    w._cmd_queue.put(WorkerCommand(CommandType.SET_MONITOR, {"active": True}))
    w._cmd_queue.put(
        WorkerCommand(CommandType.ENTER_SETUP_MODE, {"target_board": before.tolist(), "setup_id": "baipu:1"})
    )
    drain()
    assert w._sync.state == SyncState.SETUP_IN_PROGRESS

    # Reproduce frontend witness promotion advancing without setup_complete: push expected_board + re-arm.
    expected_after = before.copy()
    expected_after[4, 2] = BLACK
    w._cmd_queue.put(WorkerCommand(CommandType.SET_EXPECTED_BOARD, {"board": expected_after.tolist()}))
    w._cmd_queue.put(WorkerCommand(CommandType.SET_MOVE_ARMED, {"armed": True}))
    drain()

    assert w._sync.state == SyncState.SYNCED
    assert w._sync._target_board is None
    assert np.array_equal(w._move_detector.prev_board, expected_after)
    assert should_detect_moves(False, w._monitor, w._paused, w._move_armed, w._sync.state.value) is True

    # Confirm the next move cleanly against the synced baseline.
    observed = expected_after.copy()
    observed[5, 3] = WHITE
    move = None
    for _ in range(3):
        move = w._move_detector.detect_new_move(observed)
    assert move == (5, 3, WHITE)


@pytest.mark.parametrize("kind", ["inprocess", "subprocess"])
def test_monitor_mode_rejects_unaveraged_witness_phantom(kind):
    from katrain.vision.move_detector import MoveDetector
    from katrain.vision.sync import SyncStateMachine
    from katrain.vision.temporal import FrameAverager

    camera = _OneFrameCamera()
    worker = _inprocess_worker(camera) if kind == "inprocess" else _subprocess_motion_worker()
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=0.75, count=0)
    board = extractor.detections_to_board.return_value
    empty = np.zeros((19, 19), dtype=int)
    worker._move_detector = MoveDetector(consistency_frames=3)
    worker._move_detector.force_sync(empty)
    worker._sync = SyncStateMachine()
    worker._sync.bind()
    worker._sync.confirm_pose_lock()
    worker._expected_np = empty.copy()
    worker._bound = False
    worker._monitor = True
    worker._move_armed = True
    worker._running = True
    worker._cmd_queue = queue.Queue()
    worker._frame_count = 0
    worker._motion_is_stable = MagicMock(return_value=True)
    averager = FrameAverager(n=8)
    averager.add(np.zeros((10, 10, 3), dtype=np.uint8))
    averager.add(np.zeros((10, 10, 3), dtype=np.uint8))
    worker._averager = averager
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._prev_observed_board = board.copy()
    worker._last_stable_board = board.copy()
    worker._maybe_send_preview = MagicMock()
    worker._promote_stuck_stone = MagicMock()
    worker._maybe_publish_status = MagicMock()
    worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
    worker._active_extractor = MagicMock(return_value=extractor)
    worker._config = {"capture_fps": 100000, "use_clahe": False, "enhance": "none"}
    worker._enhance_mode = "none"
    worker._add_threshold = 0.5
    worker._ae = None
    worker._camera = camera
    worker._overlay_lock = MagicMock()
    worker._overlay = MagicMock()
    worker._state_extractor = extractor
    worker._last_detected_board = None
    worker._consecutive_failures = 0
    if kind == "subprocess":
        worker._board_finder.find_focus.return_value = (np.zeros((10, 10, 3), dtype=np.uint8), True)
        worker._witness_cell_unaveraged = MagicMock(return_value=(False, 0.0))
    else:
        worker._witness_cell_unaveraged_detections = MagicMock(return_value=(False, 0.0, []))

    remaining = 3

    def read():
        nonlocal remaining
        remaining -= 1
        if remaining == 0:
            worker._running = False
        return np.zeros((10, 10, 3), dtype=np.uint8)

    camera.read_frame = read
    (worker._loop if kind == "inprocess" else worker._processing_loop)()

    events = list(worker._event_queue.queue)
    assert [e for e in events if isinstance(e, dict) and e.get("type") == "move_confirmed"] == []
    assert len(averager._frames) == 0


def test_inprocess_unbind_and_stop_monitor_clear_ref_dispute_and_monitor_ignores_stale_dispute():
    from katrain.vision.move_detector import MoveDetector
    from katrain.vision.sync import SyncStateMachine

    w = _inprocess_worker()
    w._ref_disputed[3, 3] = True
    w._ref_evidence[3, 3] = 5
    w._reference_conflict_attempted.add((3, 3))
    w._cmd_queue.put(WorkerCommand(CommandType.UNBIND))
    w._drain_commands()
    assert not np.any(w._ref_disputed)
    assert not np.any(w._ref_evidence)
    assert w._reference_conflict_attempted == set()

    w._cmd_queue.put(WorkerCommand(CommandType.SET_MONITOR, {"active": True}))
    w._drain_commands()
    w._ref_disputed[3, 3] = True
    w._ref_evidence[3, 3] = 5
    w._reference_conflict_attempted.add((3, 3))
    w._cmd_queue.put(WorkerCommand(CommandType.SET_MONITOR, {"active": False}))
    w._drain_commands()
    assert not np.any(w._ref_disputed)
    assert not np.any(w._ref_evidence)
    assert w._reference_conflict_attempted == set()

    camera = _OneFrameCamera()
    worker = _inprocess_worker(camera)
    camera.worker = worker
    extractor = _configure_confirmation_probe(worker, peak=0.75, count=0)
    board = extractor.detections_to_board.return_value
    empty = np.zeros((19, 19), dtype=int)
    worker._move_detector = MoveDetector(consistency_frames=3)
    worker._move_detector.force_sync(empty)
    worker._sync = SyncStateMachine()
    worker._sync.bind()
    worker._sync.confirm_pose_lock()
    worker._expected_np = empty.copy()
    worker._bound = False
    worker._monitor = True
    worker._move_armed = True
    worker._ref_disputed[3, 3] = True  # Even if somehow dirty, monitor mode must not block on reference state.
    worker._running = True
    worker._cmd_queue = queue.Queue()
    worker._frame_count = 0
    worker._motion_is_stable = MagicMock(return_value=True)
    worker._averager = MagicMock()
    worker._averager.add.side_effect = lambda frame: frame
    worker._detector = MagicMock()
    worker._detector.detect.return_value = []
    worker._prev_observed_board = board.copy()
    worker._last_stable_board = board.copy()
    worker._maybe_send_preview = MagicMock()
    worker._promote_stuck_stone = MagicMock()
    worker._maybe_publish_status = MagicMock()
    worker._warp_frame = MagicMock(return_value=(np.zeros((10, 10, 3), dtype=np.uint8), True))
    worker._active_extractor = MagicMock(return_value=extractor)
    worker._config = {"capture_fps": 100000, "use_clahe": False, "enhance": "none"}
    worker._enhance_mode = "none"
    worker._add_threshold = 0.5
    worker._ae = None
    worker._camera = camera
    worker._overlay_lock = MagicMock()
    worker._overlay = MagicMock()
    worker._state_extractor = extractor
    worker._last_detected_board = None
    worker._consecutive_failures = 0

    remaining = 3

    def read():
        nonlocal remaining
        remaining -= 1
        if remaining == 0:
            worker._running = False
        return np.zeros((10, 10, 3), dtype=np.uint8)

    camera.read_frame = read
    worker._loop()

    events = list(worker._event_queue.queue)
    assert len([e for e in events if isinstance(e, dict) and e.get("type") == "move_confirmed"]) == 1
