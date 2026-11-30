import pytest

from katrain.vision.gating import (
    count_neighborhood_zncc_anomalies,
    mean_detection_confidence,
    move_event,
    should_detect_moves,
    should_feed_sync,
    should_feed_sync_frame,
)
from katrain.vision.ipc import ConfirmedMove


class _Det:
    """Minimal stub: mean_detection_confidence only reads .confidence."""

    def __init__(self, confidence: float):
        self.confidence = confidence


class TestShouldFeedSync:
    def test_bound_feeds(self):
        assert should_feed_sync(bound=True, monitor=False, paused=False)

    def test_monitor_feeds_without_bind(self):
        assert should_feed_sync(bound=False, monitor=True, paused=False)

    def test_paused_blocks_everything(self):
        assert not should_feed_sync(bound=True, monitor=True, paused=True)

    def test_neither_no_feed(self):
        assert not should_feed_sync(bound=False, monitor=False, paused=False)


class TestShouldFeedSyncFrame:
    @pytest.mark.parametrize(
        ("frame_present", "motion_stable", "expected"),
        [
            (True, False, False),
            (True, True, True),
            (False, False, True),
            (False, True, True),
        ],
    )
    def test_only_motion_unstable_frames_are_skipped(self, frame_present, motion_stable, expected):
        assert should_feed_sync_frame(frame_present, motion_stable) is expected


class TestShouldDetectMoves:
    def test_bound_detects_in_readable_states_regardless_of_move_armed(self):
        for state in ("synced", "mismatch_warning", "capture_pending"):
            assert should_detect_moves(True, False, False, False, state)

    def test_bound_blocks_board_lost_degraded_calibrating_and_setup(self):
        for state in ("board_lost", "degraded", "calibrating", "setup_in_progress"):
            assert not should_detect_moves(True, False, False, False, state)

    def test_monitor_requires_armed_and_synced(self):
        assert should_detect_moves(False, True, False, True, "synced")
        assert not should_detect_moves(False, True, False, False, "synced")  # 未 arm
        assert not should_detect_moves(False, True, False, True, "setup_in_progress")  # 摆放中

    def test_monitor_detects_freshly_placed_move_during_mismatch(self):
        # 答题时落子会让 SyncStateMachine 立刻从 synced 变 mismatch_warning。走子检测必须
        # 继续（armed = 轮到用户），否则 MoveDetector 在攒够确认帧前就被门控饿死，那颗子被
        # 误判成 illegal_change 而非 move_confirmed（物理死活答题不同步的根因）。
        assert should_detect_moves(False, True, False, True, "mismatch_warning")
        # 噪声读数会把 sync 打到 capture_pending(真实子闪断成"缺失"),此时也要继续检测
        assert should_detect_moves(False, True, False, True, "capture_pending")
        # 板面读数不可用时仍然拦截
        assert not should_detect_moves(False, True, False, True, "board_lost")
        assert not should_detect_moves(False, True, False, True, "degraded")

    def test_paused_blocks(self):
        assert not should_detect_moves(True, True, True, True, "synced")


class TestMoveEvent:
    def test_bound_yields_dataclass_for_game_poller(self):
        evt = move_event(bound=True, row=3, col=4, color=1)
        assert isinstance(evt, ConfirmedMove) and (evt.row, evt.col, evt.color) == (3, 4, 1)

    def test_monitor_yields_dict_for_ws(self):
        evt = move_event(bound=False, row=3, col=4, color=2)
        assert evt == {"type": "move_confirmed", "data": {"row": 3, "col": 4, "color": 2}}


class TestMeanDetectionConfidence:
    """空盘(0 检测)是*干净空盘*=高置信读数(1.0)，不是低置信(0.0)。

    否则死活「清盘」步骤 mean_conf 恒为 0.0 -> SyncStateMachine 10s 后滑入 DEGRADED
    -> 跳过 _check_setup -> setup_complete 永不触发 -> 清盘永远卡住。
    """

    def test_empty_board_is_confident(self):
        assert mean_detection_confidence([]) == 1.0

    def test_nonempty_returns_average(self):
        assert mean_detection_confidence([_Det(0.8), _Det(0.6)]) == pytest.approx(0.7)

    def test_single_detection(self):
        assert mean_detection_confidence([_Det(0.42)]) == pytest.approx(0.42)


class TestCountNeighborhoodZnccAnomalies:
    def test_skips_stale_reference_cells_that_held_captured_stones(self):
        import numpy as np

        sim = np.ones((19, 19), dtype=np.float32)
        sim[8, 8] = 0.40
        sim[8, 9] = 0.35
        expected = np.zeros((19, 19), dtype=int)
        observed = np.zeros((19, 19), dtype=int)
        observed[9, 9] = 1
        reference = np.zeros((19, 19), dtype=int)
        reference[8, 8] = 2
        reference[8, 9] = 2

        # Backwards compatible default (reference_board=None) sees both dropped cells.
        assert count_neighborhood_zncc_anomalies(sim, expected, observed, 9, 9) == 2
        # Passing reference_board ignores cells that previously had captured stones.
        assert count_neighborhood_zncc_anomalies(sim, expected, observed, 9, 9, reference_board=reference) == 0


class TestUnrelatedMissingExpectedCells:
    def test_distinguishes_legal_captures_from_unrelated_missing_stones(self):
        import numpy as np
        from katrain.vision.board_state import BLACK, EMPTY, WHITE
        from katrain.vision.gating import unrelated_missing_expected_cells

        expected = np.zeros((19, 19), dtype=int)
        # White at (0, 1) surrounded by Black at (1, 1), (0, 2); Black plays (0, 0) to capture (0, 1)
        expected[0, 1] = WHITE
        expected[1, 1] = BLACK
        expected[0, 2] = BLACK
        expected[9, 2] = BLACK  # unrelated stone elsewhere

        # Legal capture: (0, 1) removed, (9, 2) still present -> empty
        obs_capture = expected.copy()
        obs_capture[0, 0] = BLACK
        obs_capture[0, 1] = EMPTY
        assert unrelated_missing_expected_cells(expected, obs_capture, 0, 0, BLACK) == set()

        # Unrelated missing stone (9, 2) occluded during capture -> {(9, 2)}
        obs_capture_plus_missing = obs_capture.copy()
        obs_capture_plus_missing[9, 2] = EMPTY
        assert unrelated_missing_expected_cells(expected, obs_capture_plus_missing, 0, 0, BLACK) == {(9, 2)}

        # Non-capture move while (9, 2) is occluded -> {(9, 2)}
        obs_plain_missing = expected.copy()
        obs_plain_missing[8, 6] = BLACK
        obs_plain_missing[9, 2] = EMPTY
        assert unrelated_missing_expected_cells(expected, obs_plain_missing, 8, 6, BLACK) == {(9, 2)}


class TestShouldSuppressPendingIllegalChange:
    def test_suppresses_only_active_unclaimed_non_conflict_non_ambig_single_cell(self):
        from katrain.vision.gating import should_suppress_pending_illegal_change

        pos = (9, 9, 1)
        data = {"positions": [pos], "missing": []}
        assert (
            should_suppress_pending_illegal_change(
                "illegal_change",
                data,
                active_leader=pos,
                in_conflict=False,
                claimed_points=set(),
                ambig_diverted=None,
            )
            is True
        )
        assert (
            should_suppress_pending_illegal_change(
                "illegal_change",
                data,
                active_leader=pos,
                in_conflict=True,
                claimed_points=set(),
            )
            is False
        )
        assert (
            should_suppress_pending_illegal_change(
                "illegal_change",
                data,
                active_leader=pos,
                in_conflict=False,
                claimed_points={pos},
            )
            is False
        )
        assert (
            should_suppress_pending_illegal_change(
                "illegal_change",
                data,
                active_leader=pos,
                in_conflict=False,
                claimed_points=set(),
                ambig_diverted=pos,
            )
            is False
        )
        assert (
            should_suppress_pending_illegal_change(
                "illegal_change",
                {"positions": [pos], "missing": [(1, 1, 2)]},
                active_leader=pos,
                in_conflict=False,
                claimed_points=set(),
            )
            is False
        )
        assert (
            should_suppress_pending_illegal_change(
                "illegal_change",
                {"positions": [pos, (10, 10, 1)], "missing": []},
                active_leader=pos,
                in_conflict=False,
                claimed_points=set(),
            )
            is False
        )
