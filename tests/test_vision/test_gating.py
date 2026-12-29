import pytest

from katrain.vision.gating import (
    mean_detection_confidence,
    move_event,
    should_detect_moves,
    should_feed_sync,
    should_feed_sync_frame,
    should_recover_sync_while_paused,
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


class TestShouldRecoverSyncWhilePaused:
    @pytest.mark.parametrize("sync_state", ["board_lost", "degraded"])
    @pytest.mark.parametrize(
        ("bound", "monitor"),
        [(True, False), (False, True), (True, True)],
    )
    def test_allows_only_paused_lost_or_degraded_with_bound_or_monitor(self, bound, monitor, sync_state):
        assert should_recover_sync_while_paused(bound, monitor, True, sync_state) is True

    @pytest.mark.parametrize(
        ("bound", "monitor", "paused", "sync_state"),
        [
            (True, False, False, "board_lost"),
            (False, True, False, "degraded"),
            (True, False, True, "synced"),
            (True, False, True, "mismatch_warning"),
            (True, False, True, "capture_pending"),
            (True, False, True, "setup_in_progress"),
            (True, False, True, "unbound"),
            (True, False, True, "calibrating"),
            (False, False, True, "board_lost"),
            (False, False, True, "degraded"),
        ],
    )
    def test_rejects_other_combinations(self, bound, monitor, paused, sync_state):
        assert should_recover_sync_while_paused(bound, monitor, paused, sync_state) is False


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
