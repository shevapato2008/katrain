import json

import numpy as np
import pytest

from katrain.vision.board_state import BLACK, EMPTY, WHITE
from katrain.vision.sync import (
    SyncEvent,
    SyncEventType,
    SyncState,
    SyncStateMachine,
    game_state_stones_to_board,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def empty_board(size: int = 19) -> np.ndarray:
    return np.zeros((size, size), dtype=int)


def board_with(stones: dict[tuple[int, int], int], size: int = 19) -> np.ndarray:
    """Build a board with specific stones.  stones = {(row, col): color}."""
    board = empty_board(size)
    for (r, c), color in stones.items():
        board[r, c] = color
    return board


# ---------------------------------------------------------------------------
# Tests: game_state_stones_to_board
# ---------------------------------------------------------------------------


class TestGameStateStonesToBoard:
    def test_empty_stones_list(self):
        board = game_state_stones_to_board([], board_size=19)
        assert board.shape == (19, 19)
        assert np.all(board == EMPTY)

    def test_single_black_stone(self):
        # col=3, gtp_row=15 => vision_row = 19-1-15 = 3
        stones = [["B", [3, 15], 0.0, 1]]
        board = game_state_stones_to_board(stones, board_size=19)
        assert board[3, 3] == BLACK

    def test_pass_moves_are_skipped(self):
        stones = [
            ["B", [3, 15], 0.0, 1],
            ["W", None, 0.0, 2],  # pass
            ["B", [4, 14], 0.0, 3],
        ]
        board = game_state_stones_to_board(stones, board_size=19)
        assert board[3, 3] == BLACK
        assert board[4, 4] == BLACK
        # No crash from None coords, and pass does not place a stone.
        non_empty = np.count_nonzero(board)
        assert non_empty == 2

    def test_mix_of_black_and_white_stones_with_y_flip(self):
        stones = [
            ["B", [0, 18], 0.0, 1],  # vision_row=0, col=0  (top-left)
            ["W", [18, 0], 0.0, 2],  # vision_row=18, col=18 (bottom-right)
        ]
        board = game_state_stones_to_board(stones, board_size=19)
        assert board[0, 0] == BLACK
        assert board[18, 18] == WHITE

    def test_9x9_board(self):
        # col=4, gtp_row=4 => vision_row = 9-1-4 = 4 (center of 9x9)
        stones = [["B", [4, 4], 0.0, 1]]
        board = game_state_stones_to_board(stones, board_size=9)
        assert board.shape == (9, 9)
        assert board[4, 4] == BLACK
        assert np.count_nonzero(board) == 1


# ---------------------------------------------------------------------------
# Tests: SyncStateMachine
# ---------------------------------------------------------------------------


class TestSyncStateMachineNormalPlayFlow:
    """Test 6: UNBOUND -> CALIBRATING -> SYNCED, then matching board stays SYNCED."""

    def test_normal_play_lifecycle(self):
        sm = SyncStateMachine(board_size=19)
        assert sm.state == SyncState.UNBOUND

        sm.bind()
        assert sm.state == SyncState.CALIBRATING

        sm.confirm_pose_lock()
        assert sm.state == SyncState.SYNCED

        expected = empty_board()
        sm.set_expected_board(expected)

        events = sm.update(expected.copy(), mean_confidence=0.9, timestamp=1000.0)
        assert sm.state == SyncState.SYNCED
        # No mismatch, so no events (or a SYNCED event if state changed, but it was already SYNCED).
        illegal_events = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert len(illegal_events) == 0


class TestSyncStateMachineCaptureFlow:
    """Test 7: Capture pending -> cleared -> SYNCED.

    Migrated to the digital-authority pattern (Codex Blocker 2 / Task 5): under the
    new four-way diff, "expected stone the player hasn't placed yet" is
    placement_pending, not capture_pending (see TestDigitalAuthorityDiff). Now
    CAPTURE_PENDING is reserved for an actual digital capture — expected goes from
    "has stone" to EMPTY while the physical stone is still on the board
    (prev == observed). This test drives that sequence explicitly instead of relying
    on a single set_expected_board() call.
    """

    def test_capture_pending_and_cleared(self):
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()

        # Stone at (5, 5) is placed both digitally and physically -> synced.
        with_stone = board_with({(5, 5): BLACK})
        sm.set_expected_board(with_stone)
        sm.update(with_stone.copy(), mean_confidence=0.9, timestamp=999.0)
        assert sm.state == SyncState.SYNCED

        # Digital side captures the stone (engine says it's gone), but the physical
        # stone is still sitting on the board -> CAPTURE_PENDING.
        without_stone = empty_board()
        sm.set_expected_board(without_stone)
        events = sm.update(with_stone.copy(), mean_confidence=0.9, timestamp=1000.0)

        assert sm.state == SyncState.CAPTURE_PENDING
        capture_events = [e for e in events if e.type == SyncEventType.CAPTURE_PENDING]
        assert len(capture_events) == 1
        assert capture_events[0].data["positions"] == [(5, 5, BLACK)]

        # Now the stone is physically removed (observed matches the new expected).
        events2 = sm.update(without_stone.copy(), mean_confidence=0.9, timestamp=1001.0)
        cleared_events = [e for e in events2 if e.type == SyncEventType.CAPTURES_CLEARED]
        assert len(cleared_events) == 1
        assert sm.state == SyncState.SYNCED


class TestSyncStateMachineIllegalChange:
    """Test 8: Stable mismatch triggers ILLEGAL_CHANGE after N frames; single frame does not."""

    def test_illegal_change_after_n_frames(self):
        sm = SyncStateMachine(board_size=19, illegal_change_frames=5)
        sm.bind()
        sm.confirm_pose_lock()

        expected = empty_board()
        sm.set_expected_board(expected)

        observed_with_extra = board_with({(3, 3): BLACK})

        # Frames 1..4: no ILLEGAL_CHANGE yet
        for i in range(4):
            events = sm.update(observed_with_extra, mean_confidence=0.9, timestamp=1000.0 + i)
            illegal = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
            assert len(illegal) == 0, f"Should not fire on frame {i + 1}"

        # Frame 5: triggers ILLEGAL_CHANGE
        events = sm.update(observed_with_extra, mean_confidence=0.9, timestamp=1004.0)
        illegal = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert len(illegal) == 1
        assert sm.state == SyncState.MISMATCH_WARNING

    def test_single_frame_flicker_does_not_trigger(self):
        """Test 15: Transient noise for 1 frame does not trigger ILLEGAL_CHANGE."""
        sm = SyncStateMachine(board_size=19, illegal_change_frames=5)
        sm.bind()
        sm.confirm_pose_lock()

        expected = empty_board()
        sm.set_expected_board(expected)

        observed_with_extra = board_with({(3, 3): BLACK})
        # One frame with unexpected stone
        events = sm.update(observed_with_extra, mean_confidence=0.9, timestamp=1000.0)
        illegal = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert len(illegal) == 0

        # Back to normal
        events = sm.update(expected.copy(), mean_confidence=0.9, timestamp=1001.0)
        assert sm.state == SyncState.SYNCED


class TestSyncStateMachineBoardLost:
    """Test 9: Many simultaneous differences trigger BOARD_LOST."""

    def test_board_displacement_triggers_board_lost(self):
        sm = SyncStateMachine(board_size=19, board_lost_threshold=10)
        sm.bind()
        sm.confirm_pose_lock()

        expected = empty_board()
        sm.set_expected_board(expected)

        # Place 12 stones at once -> exceeds threshold of 10
        stones = {}
        for i in range(12):
            stones[(i, 0)] = BLACK
        observed = board_with(stones)

        events = sm.update(observed, mean_confidence=0.9, timestamp=1000.0)
        assert sm.state == SyncState.BOARD_LOST
        lost_events = [e for e in events if e.type == SyncEventType.BOARD_LOST]
        assert len(lost_events) == 1

    def test_large_legal_capture_exempt_prevents_false_board_lost(self):
        sm = SyncStateMachine(board_size=19, board_lost_threshold=10)
        sm.bind()
        sm.confirm_pose_lock()

        # 12-stone White group surrounded by 13 Black stones
        white_12 = {(r, c) for r in range(4, 7) for c in range(4, 8)}
        stones = {cell: WHITE for cell in white_12}
        for c in range(4, 8):
            stones[(3, c)] = BLACK
            stones[(7, c)] = BLACK
        for r in range(4, 7):
            stones[(r, 3)] = BLACK
        stones[(4, 8)] = BLACK
        stones[(5, 8)] = BLACK
        expected = board_with(stones)
        sm.set_expected_board(expected)
        sm.update(expected.copy(), mean_confidence=0.9, timestamp=1000.0)

        # User places capturing stone at (6, 8) and lifts all 12 captured White stones
        observed = expected.copy()
        for r, c in white_12:
            observed[r, c] = EMPTY
        observed[6, 8] = BLACK

        events = sm.update(
            observed,
            mean_confidence=0.9,
            timestamp=1001.0,
            legal_capture_exempt=white_12,
        )
        assert SyncEventType.BOARD_LOST not in [e.type for e in events]
        assert sm.state != SyncState.BOARD_LOST

        # Without legal_capture_exempt, the same 12 missing + 1 unexpected triggers BOARD_LOST
        sm_no_exempt = SyncStateMachine(board_size=19, board_lost_threshold=10)
        sm_no_exempt.bind()
        sm_no_exempt.confirm_pose_lock()
        sm_no_exempt.set_expected_board(expected)
        sm_no_exempt.update(expected.copy(), mean_confidence=0.9, timestamp=1000.0)
        events_lost = sm_no_exempt.update(observed, mean_confidence=0.9, timestamp=1001.0)
        assert SyncEventType.BOARD_LOST in [e.type for e in events_lost]
        assert sm_no_exempt.state == SyncState.BOARD_LOST


class TestSyncStateMachineBoardRecovery:
    """Test 10: BOARD_LOST recovery when board is detected again with matching state."""

    def test_board_lost_recovery(self):
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()

        expected = empty_board()
        sm.set_expected_board(expected)

        # Lose the board (board_detected=False)
        events = sm.update(None, mean_confidence=0.0, board_detected=False, timestamp=1000.0)
        assert sm.state == SyncState.BOARD_LOST
        lost_events = [e for e in events if e.type == SyncEventType.BOARD_LOST]
        assert len(lost_events) == 1

        # Re-acquire the board with matching state
        events = sm.update(expected.copy(), mean_confidence=0.9, board_detected=True, timestamp=1001.0)
        reacquired = [e for e in events if e.type == SyncEventType.BOARD_REACQUIRED]
        assert len(reacquired) == 1
        assert sm.state == SyncState.SYNCED


class TestSyncStateMachineTsumegoSetup:
    """Test 11 & 12: Setup mode for tsumego problems."""

    def test_setup_progress_and_complete(self):
        """Test 11: Partial match emits SETUP_PROGRESS, full match emits SETUP_COMPLETE."""
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()

        target = board_with({(3, 3): BLACK, (4, 4): WHITE, (5, 5): BLACK})
        sm.enter_setup_mode(target)
        assert sm.state == SyncState.SETUP_IN_PROGRESS

        # Partial match: only one stone placed
        observed_partial = board_with({(3, 3): BLACK})
        events = sm.update(observed_partial, mean_confidence=0.9, timestamp=1000.0)

        progress_events = [e for e in events if e.type == SyncEventType.SETUP_PROGRESS]
        assert len(progress_events) == 1
        assert progress_events[0].data["matched"] == 1
        assert progress_events[0].data["total"] == 3
        assert len(progress_events[0].data["missing"]) == 2
        assert sm.state == SyncState.SETUP_IN_PROGRESS

        # Full match: all stones placed
        events = sm.update(target.copy(), mean_confidence=0.9, timestamp=1001.0)

        progress_events = [e for e in events if e.type == SyncEventType.SETUP_PROGRESS]
        complete_events = [e for e in events if e.type == SyncEventType.SETUP_COMPLETE]
        assert len(progress_events) == 1
        assert progress_events[0].data["matched"] == 3
        assert len(complete_events) == 1
        assert sm.state == SyncState.SYNCED

    def test_setup_wrong_color_counts_as_missing(self):
        """Test 12: Target has BLACK at (3,3), observed has WHITE -> not matched."""
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()

        target = board_with({(3, 3): BLACK})
        sm.enter_setup_mode(target)

        # Wrong color at (3, 3)
        observed_wrong = board_with({(3, 3): WHITE})
        events = sm.update(observed_wrong, mean_confidence=0.9, timestamp=1000.0)

        progress_events = [e for e in events if e.type == SyncEventType.SETUP_PROGRESS]
        assert len(progress_events) == 1
        assert progress_events[0].data["matched"] == 0
        assert progress_events[0].data["total"] == 1
        assert progress_events[0].data["missing"] == [[3, 3]]
        assert sm.state == SyncState.SETUP_IN_PROGRESS


class TestSyncStateMachineDegradedMode:
    """Test 13: Low confidence triggers DEGRADED; recovery after sustained high confidence."""

    def test_degraded_entry_and_exit(self):
        sm = SyncStateMachine(
            board_size=19,
            degraded_confidence=0.35,
            degraded_recovery=0.45,
            degraded_enter_seconds=10.0,
            degraded_exit_seconds=5.0,
        )
        sm.bind()
        sm.confirm_pose_lock()

        expected = empty_board()
        sm.set_expected_board(expected)
        observed = expected.copy()

        t = 1000.0

        # Low confidence for 9 seconds: not yet degraded
        sm.update(observed, mean_confidence=0.30, timestamp=t)
        t += 9.0
        events = sm.update(observed, mean_confidence=0.30, timestamp=t)
        degraded = [e for e in events if e.type == SyncEventType.DEGRADED]
        assert len(degraded) == 0
        assert sm.state != SyncState.DEGRADED

        # Low confidence for >10 seconds total: enter degraded
        t += 1.5
        events = sm.update(observed, mean_confidence=0.30, timestamp=t)
        degraded = [e for e in events if e.type == SyncEventType.DEGRADED]
        assert len(degraded) == 1
        assert sm.state == SyncState.DEGRADED

        # While degraded, high confidence for 4 seconds: not yet recovered
        t += 0.1
        sm.update(observed, mean_confidence=0.50, timestamp=t)
        t += 4.0
        events = sm.update(observed, mean_confidence=0.50, timestamp=t)
        synced = [e for e in events if e.type == SyncEventType.SYNCED]
        assert len(synced) == 0
        assert sm.state == SyncState.DEGRADED

        # High confidence for >5 seconds total: recover
        t += 1.5
        events = sm.update(observed, mean_confidence=0.50, timestamp=t)
        synced = [e for e in events if e.type == SyncEventType.SYNCED]
        assert len(synced) == 1
        assert sm.state == SyncState.SYNCED

    def test_enter_setup_mode_clears_stale_degraded_countdown(self):
        """清盘回归：已 degraded 的空盘上重新 arm setup，不应被陈旧 degraded 计时器
        当帧打回 DEGRADED 而饿死 setup 检测——应立即 SETUP_COMPLETE。

        复现用户场景：先清空棋盘（盘空 >10s -> DEGRADED），再点「使用物理棋盘」
        （arm 空盘 setup 目标）。修复前：enter_setup_mode 抬回 SETUP_IN_PROGRESS 但
        留着旧 degraded timer，下一帧 mean_conf=0.0 立刻重回 DEGRADED，_check_setup
        永远轮不到，"请清空棋盘" 永久卡住。
        """
        sm = SyncStateMachine(board_size=19, degraded_enter_seconds=10.0)
        sm.bind()
        sm.confirm_pose_lock()
        sm.set_expected_board(empty_board())
        observed = empty_board()

        # 空盘低置信 >10s -> DEGRADED
        sm.update(observed, mean_confidence=0.30, timestamp=1000.0)
        sm.update(observed, mean_confidence=0.30, timestamp=1011.0)
        assert sm.state == SyncState.DEGRADED

        # 前端进物理模式：arm 空盘 setup 目标
        sm.enter_setup_mode(empty_board())
        assert sm.state == SyncState.SETUP_IN_PROGRESS

        # 下一帧空盘（即便 worker 仍喂 0.0），不该被旧计时器打回 degraded
        events = sm.update(observed, mean_confidence=0.0, timestamp=1012.0)
        complete = [e for e in events if e.type == SyncEventType.SETUP_COMPLETE]
        assert len(complete) == 1
        assert sm.state == SyncState.SYNCED


class TestSyncStateMachineCaptureStickyBehavior:
    """Test 14: CAPTURE_PENDING persists until stones are physically removed.

    Migrated to the digital-authority pattern (Codex Blocker 2 / Task 5) — see the
    docstring on TestSyncStateMachineCaptureFlow. Both stones are placed digitally
    and physically first, then digitally captured, so the physical stones remain
    and removal_needed classifies them as CAPTURE_PENDING (prev == observed at both
    points), exercising the same sticky still_pending behavior as before.
    """

    def test_capture_pending_persists_across_frames(self):
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()

        # Both stones placed digitally and physically -> synced.
        with_stones = board_with({(5, 5): BLACK, (5, 6): BLACK})
        sm.set_expected_board(with_stones)
        sm.update(with_stones.copy(), mean_confidence=0.9, timestamp=999.0)
        assert sm.state == SyncState.SYNCED

        # Digital side captures both stones; physically they're still on the board.
        without_stones = empty_board()
        sm.set_expected_board(without_stones)
        events = sm.update(with_stones.copy(), mean_confidence=0.9, timestamp=1000.0)
        assert sm.state == SyncState.CAPTURE_PENDING

        # One stone physically removed, but the other still on the board.
        # pending_captures = [(5, 5, BLACK), (5, 6, BLACK)] from the initial pass.
        # On this frame: observed[5,5]=EMPTY (not still pending), observed[5,6]=BLACK (still pending).
        observed_one_remaining = board_with({(5, 6): BLACK})
        events = sm.update(observed_one_remaining, mean_confidence=0.9, timestamp=1001.0)
        assert sm.state == SyncState.CAPTURE_PENDING

        # Both stones now physically absent -> matches new expected -> cleared.
        events = sm.update(without_stones.copy(), mean_confidence=0.9, timestamp=1002.0)
        cleared = [e for e in events if e.type == SyncEventType.CAPTURES_CLEARED]
        assert len(cleared) == 1
        assert sm.state == SyncState.SYNCED


class TestSyncStateMachineTransientNoise:
    """Test 15 (extra coverage): Multi-frame but changing noise does not trigger ILLEGAL_CHANGE."""

    def test_changing_noise_resets_mismatch_count(self):
        sm = SyncStateMachine(board_size=19, illegal_change_frames=5)
        sm.bind()
        sm.confirm_pose_lock()

        expected = empty_board()
        sm.set_expected_board(expected)

        # Alternate between two different unexpected patterns -- count should reset each time
        noise_a = board_with({(3, 3): BLACK})
        noise_b = board_with({(4, 4): WHITE})

        for i in range(10):
            noise = noise_a if i % 2 == 0 else noise_b
            events = sm.update(noise, mean_confidence=0.9, timestamp=1000.0 + i)
            illegal = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
            assert len(illegal) == 0, f"Should not fire on frame {i}"


class TestSyncStateMachineUnbound:
    """Test 16: UNBOUND state ignores all updates."""

    def test_unbound_ignores_updates(self):
        sm = SyncStateMachine(board_size=19)
        assert sm.state == SyncState.UNBOUND

        observed = board_with({(0, 0): BLACK, (18, 18): WHITE})
        events = sm.update(observed, mean_confidence=0.9, timestamp=1000.0)
        assert events == []
        assert sm.state == SyncState.UNBOUND


class TestSetupModeExtraStones:
    def _machine_in_setup(self, target):
        m = SyncStateMachine()
        m.bind()
        m.confirm_pose_lock()
        m.enter_setup_mode(target)
        return m

    def test_extra_stone_reported_and_blocks_complete(self):
        target = board_with({(3, 3): BLACK})
        m = self._machine_in_setup(target)
        observed = board_with({(3, 3): BLACK, (5, 5): BLACK})  # 目标满足但多一颗
        events = m.update(observed)
        progress = [e for e in events if e.type == SyncEventType.SETUP_PROGRESS]
        assert progress and progress[0].data["extra"] == [[5, 5, BLACK]]
        assert progress[0].data["matched"] == 1
        assert not [e for e in events if e.type == SyncEventType.SETUP_COMPLETE]
        assert m.state == SyncState.SETUP_IN_PROGRESS

    def test_wrong_color_on_target_in_both_lists(self):
        """target 黑点上摆了白子：missing（缺黑）+ extra（多白）同时上报。"""
        target = board_with({(3, 3): BLACK})
        m = self._machine_in_setup(target)
        events = m.update(board_with({(3, 3): WHITE}))
        progress = [e for e in events if e.type == SyncEventType.SETUP_PROGRESS][0]
        assert progress.data["missing"] == [[3, 3]]
        assert progress.data["extra"] == [[3, 3, WHITE]]
        assert not [e for e in events if e.type == SyncEventType.SETUP_COMPLETE]

    def test_complete_requires_exact_equality(self):
        target = board_with({(3, 3): BLACK, (4, 4): WHITE})
        m = self._machine_in_setup(target)
        events = m.update(board_with({(3, 3): BLACK, (4, 4): WHITE}))
        assert [e for e in events if e.type == SyncEventType.SETUP_COMPLETE]
        assert m.state == SyncState.SYNCED

    def test_empty_target_clearing_flow(self):
        """清盘引导：target=空盘，盘上残子全部作为 extra 上报。"""
        m = self._machine_in_setup(empty_board())
        events = m.update(board_with({(0, 0): WHITE}))
        progress = [e for e in events if e.type == SyncEventType.SETUP_PROGRESS]
        assert progress[0].data == {"matched": 0, "total": 0, "missing": [], "extra": [[0, 0, WHITE]]}
        assert not [e for e in events if e.type == SyncEventType.SETUP_COMPLETE]
        events = m.update(empty_board())
        assert [e for e in events if e.type == SyncEventType.SETUP_COMPLETE]


class TestDigitalAuthorityDiff:
    """After the orchestrator pushes expected on every game_update (digital authority)."""

    def _synced_machine(self, expected):
        sm = SyncStateMachine()
        sm.bind()
        sm.confirm_pose_lock()
        sm.set_expected_board(expected)
        return sm

    def test_newly_expected_stone_is_placement_pending_not_capture(self):
        sm = self._synced_machine(empty_board())
        with_ai = board_with({(3, 3): 1})
        sm.set_expected_board(with_ai)  # AI 数字落子
        events = sm.update(observed_board=empty_board())  # 用户还没摆
        types = [e.type for e in events]
        assert SyncEventType.CAPTURE_PENDING not in types
        assert SyncEventType.ILLEGAL_CHANGE not in types
        assert sm.state == SyncState.SYNCED  # 待摆放不是异常

    def test_digital_capture_emits_capture_pending_until_removed(self):
        before = board_with({(5, 5): 2, (3, 3): 1})
        sm = self._synced_machine(before)
        sm.update(observed_board=before)
        after = board_with({(3, 3): 1})  # 数字盘提掉 (5,5)
        sm.set_expected_board(after)
        events = sm.update(observed_board=before)  # 物理盘白子还在
        pend = [e for e in events if e.type == SyncEventType.CAPTURE_PENDING]
        assert pend and (5, 5, 2) in [tuple(p) for p in pend[0].data["positions"]]
        events = sm.update(observed_board=after)  # 拿掉
        assert SyncEventType.CAPTURES_CLEARED in [e.type for e in events]

    def test_truly_unexpected_stone_still_illegal_change_with_missing(self):
        # 场景刻意不含「待拿除」差异（removal 会先走 sticky CAPTURE_PENDING 分支）：
        # 期望新增 (9,9) 白（待摆放），观测却在 (15,15) 乱放一子。
        sm = self._synced_machine(empty_board())
        sm.set_expected_board(board_with({(9, 9): 2}))
        bad = board_with({(15, 15): 1})
        events = []
        for _ in range(5):  # illegal_change_frames 默认 5
            events = sm.update(observed_board=bad)
        illegal = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert illegal
        assert (15, 15, 1) in [tuple(p) for p in illegal[0].data["positions"]]
        # missing = 待摆放清单（供恢复对话框），且它自己不构成异常
        assert (9, 9, 2) in [tuple(p) for p in illegal[0].data["missing"]]

    def test_stolen_live_stone_is_anomaly_not_capture(self):
        # 评审 Codex Blocker 2 回归：盘上活子被误拿走（数字盘没提它）——绝不能走
        # CAPTURE_PENDING→秒清除把异常吞掉；必须进 mismatch 防抖流并列入 missing。
        #
        # Changed premise (D5/Task 6): a missing live stone is now ALSO held for
        # missing_hold_seconds (default 7s) of elapsed wall-clock before the old
        # illegal_change_frames stability debounce even starts counting — so this needs
        # explicit timestamps spanning real time, not just 5 frames at the same instant.
        live = board_with({(3, 3): 1, (5, 5): 2})
        sm = self._synced_machine(live)
        sm.update(observed_board=live, timestamp=0.0)
        sm.set_expected_board(live)  # prev = live（无数字侧变化）
        gone = board_with({(3, 3): 1})  # (5,5) 白子被拿走
        all_events = []
        for i in range(20):  # spans well past missing_hold_seconds (7s) at 1s/frame
            all_events += sm.update(observed_board=gone, timestamp=1.0 + i * 1.0)
        types = [e.type for e in all_events]
        assert SyncEventType.CAPTURE_PENDING not in types
        illegal = [e for e in all_events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert illegal
        assert (5, 5, 2) in [tuple(p) for p in illegal[0].data["missing"]]

    def test_setup_complete_resets_prev_so_vanished_stone_is_anomaly(self):
        # Regression: SETUP_COMPLETE must reset prev-expected, else an orphaned prev
        # can silently swallow a vanished live stone into placement_pending.
        #
        # Changed premise (D5/Task 6): see test_stolen_live_stone_is_anomaly_not_capture —
        # the missing path now also needs missing_hold_seconds of elapsed wall-clock.
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()
        # Prior digital-authority play leaves an orphaned prev, EMPTY at the tsumego spots.
        sm.set_expected_board(board_with({(0, 0): 1}))
        sm.set_expected_board(board_with({(0, 0): 1}))  # prev now = {(0,0):BLACK}
        # Enter and complete a tsumego at different locations.
        target = board_with({(5, 5): 1, (5, 6): 2})
        sm.enter_setup_mode(target)
        sm.update(observed_board=target.copy(), timestamp=0.0)  # -> SETUP_COMPLETE, state SYNCED
        # A live stone now vanishes before any new set_expected_board push.
        gone = board_with({(5, 5): 1})  # (5,6) white removed
        all_events = []
        for i in range(20):  # spans well past missing_hold_seconds (7s) at 1s/frame
            all_events += sm.update(observed_board=gone, timestamp=1.0 + i * 1.0)
        # With prev reset (None), (5,6) -> missing_anomaly -> illegal_change. Without the fix,
        # stale prev[(5,6)]==EMPTY would (wrongly) make it placement_pending (silent).
        illegal = [e for e in all_events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert illegal, "vanished live stone after SETUP_COMPLETE must raise an anomaly, not be swallowed"
        assert (5, 6, 2) in [tuple(p) for p in illegal[0].data["missing"]]


class TestExpectedBoardAcknowledgement:
    def _synced_machine(self, **kwargs):
        sm = SyncStateMachine(board_size=19, **kwargs)
        sm.bind()
        sm.confirm_pose_lock()
        return sm

    def test_exact_board_acks_new_revision_while_already_synced(self):
        sm = self._synced_machine()
        expected = empty_board()

        sm.set_expected_board(expected, expected_node_id=101)
        events = sm.update(expected.copy())

        assert events == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 101})]
        assert sm.state == SyncState.SYNCED

    def test_exact_board_acks_revision_only_once_across_repeated_frames(self):
        sm = self._synced_machine()
        expected = empty_board()
        sm.set_expected_board(expected, expected_node_id=101)

        first = sm.update(expected.copy())
        second = sm.update(expected.copy())
        third = sm.update(expected.copy())

        assert first == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 101})]
        assert second == []
        assert third == []

    def test_same_matrix_with_new_revision_rearms_one_ack(self):
        sm = self._synced_machine()
        expected = empty_board()
        sm.set_expected_board(expected, expected_node_id=101)
        sm.update(expected.copy())

        sm.set_expected_board(expected.copy(), expected_node_id=102)
        first = sm.update(expected.copy())
        second = sm.update(expected.copy())

        assert first == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 102})]
        assert second == []

    def test_none_cancels_revision_and_allows_same_id_to_rearm(self):
        sm = self._synced_machine()
        expected = empty_board()
        sm.set_expected_board(expected, expected_node_id=101)

        sm.set_expected_board(expected.copy(), expected_node_id=None)
        assert sm.update(expected.copy()) == []

        sm.set_expected_board(expected.copy(), expected_node_id=101)
        assert sm.update(expected.copy()) == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 101})]

    def test_placement_pending_only_does_not_ack_revision(self):
        sm = self._synced_machine()
        empty = empty_board()
        sm.set_expected_board(empty)
        sm.update(empty.copy())

        expected = board_with({(3, 3): BLACK})
        sm.set_expected_board(expected, expected_node_id=101)
        events = sm.update(empty.copy())

        assert [e for e in events if e.data.get("expected_node_id") == 101] == []
        assert sm.state == SyncState.SYNCED

    def test_degraded_exit_defers_versioned_ack_until_next_usable_frame(self):
        sm = self._synced_machine(degraded_enter_seconds=1.0, degraded_exit_seconds=1.0)
        expected = empty_board()
        sm.set_expected_board(expected)

        sm.update(expected.copy(), mean_confidence=0.30, timestamp=1000.0)
        sm.update(expected.copy(), mean_confidence=0.30, timestamp=1002.0)
        assert sm.state == SyncState.DEGRADED

        sm.set_expected_board(expected.copy(), expected_node_id=101)
        sm.update(expected.copy(), mean_confidence=0.50, timestamp=1003.0)
        recovery_events = sm.update(expected.copy(), mean_confidence=0.50, timestamp=1005.0)

        assert recovery_events == [SyncEvent(SyncEventType.SYNCED)]
        assert sm.update(expected.copy(), mean_confidence=0.50, timestamp=1006.0) == [
            SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 101})
        ]

    def test_exact_recovery_emits_only_one_versioned_synced_event(self):
        sm = self._synced_machine()
        expected = empty_board()
        sm.set_expected_board(expected, expected_node_id=101)

        sm.update(board_with({(3, 3): BLACK}))
        assert sm.state == SyncState.MISMATCH_WARNING

        assert sm.update(expected.copy()) == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 101})]

    def test_capture_cleared_frame_carries_versioned_ack(self):
        sm = self._synced_machine()
        before_capture = board_with({(5, 5): WHITE})
        after_capture = empty_board()
        sm.set_expected_board(before_capture)
        sm.update(before_capture.copy())

        sm.set_expected_board(after_capture, expected_node_id=101)
        assert sm.update(before_capture.copy()) == [
            SyncEvent(SyncEventType.CAPTURE_PENDING, {"positions": [(5, 5, WHITE)]})
        ]

        assert sm.update(after_capture.copy()) == [
            SyncEvent(SyncEventType.CAPTURES_CLEARED),
            SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 101}),
        ]

    def test_setup_completion_cancels_old_revision(self):
        sm = self._synced_machine()
        target = board_with({(3, 3): BLACK})
        sm.set_expected_board(empty_board(), expected_node_id=101)

        sm.enter_setup_mode(target)
        setup_events = sm.update(target.copy())
        assert SyncEventType.SETUP_COMPLETE in [event.type for event in setup_events]

        assert sm.update(target.copy()) == []
        sm.set_expected_board(target.copy(), expected_node_id=101)
        assert sm.update(target.copy()) == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 101})]

    def test_new_exact_revision_supersedes_stale_capture_pending(self):
        sm = self._synced_machine()
        physical = board_with({(5, 5): WHITE})
        sm.set_expected_board(physical)
        sm.update(physical.copy())

        sm.set_expected_board(empty_board(), expected_node_id=101)
        assert sm.update(physical.copy()) == [SyncEvent(SyncEventType.CAPTURE_PENDING, {"positions": [(5, 5, WHITE)]})]

        sm.set_expected_board(physical.copy(), expected_node_id=102)
        assert sm.update(physical.copy()) == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 102})]
        assert sm.state == SyncState.SYNCED

    def test_reset_cancels_unacknowledged_revision(self):
        sm = self._synced_machine()
        expected = empty_board()
        sm.set_expected_board(expected, expected_node_id=101)

        sm.reset(expected.copy())
        events = sm.update(expected.copy())

        assert [e for e in events if e.data.get("expected_node_id") == 101] == []

    def test_exact_new_stone_promotes_baseline_for_later_missing_anomaly(self):
        # Changed premise (D5/Task 6): the missing path now also needs
        # missing_hold_seconds (default 7s) of elapsed wall-clock before the old
        # illegal_change_frames stability debounce starts counting — see
        # TestDigitalAuthorityDiff.test_stolen_live_stone_is_anomaly_not_capture.
        sm = self._synced_machine()
        empty = empty_board()
        sm.set_expected_board(empty)
        sm.update(empty.copy(), timestamp=0.0)

        with_stone = board_with({(3, 3): BLACK})
        sm.set_expected_board(with_stone, expected_node_id=101)
        assert sm.update(with_stone.copy(), timestamp=0.0) == [
            SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 101})
        ]

        events = []
        for i in range(20):  # spans well past missing_hold_seconds (7s) at 1s/frame
            events += sm.update(empty.copy(), timestamp=1.0 + i * 1.0)

        assert SyncEventType.CAPTURE_PENDING not in [e.type for e in events]
        illegal = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert illegal
        assert illegal[0].data["missing"] == [(3, 3, BLACK)]


class TestEventPayloadsAreJsonSerializable:
    """Regression: sync events flow to the frontend via websocket.send_json (/ws/vision),
    which uses json.dumps — numpy.int64 positions from np.where would crash the socket and
    silently kill the on-screen confirmation UX. Positions/missing must be plain python ints."""

    def _synced(self, expected):
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()
        sm.set_expected_board(expected)
        return sm

    def test_capture_pending_positions_json_serializable(self):
        before = board_with({(5, 5): WHITE, (3, 3): BLACK})
        sm = self._synced(before)
        sm.update(observed_board=before)
        sm.set_expected_board(board_with({(3, 3): BLACK}))  # digital capture of (5,5)
        events = sm.update(observed_board=before)  # physical stone still there
        pend = [e for e in events if e.type == SyncEventType.CAPTURE_PENDING]
        assert pend
        for r, c, clr in pend[0].data["positions"]:
            assert type(r) is int and type(c) is int  # not numpy.int64
        json.dumps({"type": pend[0].type.value, "data": pend[0].data})  # must not raise

    def test_illegal_change_positions_and_missing_json_serializable(self):
        sm = self._synced(empty_board())
        sm.set_expected_board(board_with({(9, 9): WHITE}))  # placement_pending target
        bad = board_with({(15, 15): BLACK})  # unexpected extra
        events = []
        for _ in range(5):
            events = sm.update(observed_board=bad)
        illegal = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert illegal
        for r, c, clr in illegal[0].data["positions"] + illegal[0].data["missing"]:
            assert type(r) is int and type(c) is int
        json.dumps({"type": illegal[0].type.value, "data": illegal[0].data})  # must not raise

    def test_setup_progress_missing_json_serializable(self):
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()
        sm.enter_setup_mode(board_with({(3, 3): BLACK, (5, 5): WHITE}))
        events = sm.update(observed_board=board_with({(3, 3): BLACK}))  # partial → SETUP_PROGRESS
        prog = [e for e in events if e.type == SyncEventType.SETUP_PROGRESS]
        assert prog
        for r, c in prog[0].data["missing"]:
            assert type(r) is int and type(c) is int
        json.dumps({"type": prog[0].type.value, "data": prog[0].data})  # must not raise


class TestMissingStoneHold:
    """L4: a live stone vision cannot see is not reported until it has been
    continuously invisible for both a real elapsed period AND a minimum number of
    frames we actually looked at. The old gate was illegal_change_frames (5), which at
    the board's 6-15 fps is 0.3-0.8s — an arm passing over the board."""

    def _synced(self, expected, **kwargs):
        sm = SyncStateMachine(**kwargs)
        sm.bind()
        sm.confirm_pose_lock()
        sm.set_expected_board(expected)
        return sm

    def _established(self, sm, expected):
        """Drive one matching frame so the stone counts as live, not placement-pending."""
        sm.update(observed_board=expected, timestamp=0.0)

    def test_brief_occlusion_does_not_report_missing(self):
        expected = board_with({(3, 3): 1})
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        self._established(sm, expected)

        gone = empty_board()
        for i in range(10):  # 10 frames over 2 seconds
            events = sm.update(observed_board=gone, timestamp=1.0 + i * 0.2)
            assert SyncEventType.ILLEGAL_CHANGE not in [e.type for e in events]

    def test_sustained_absence_does_report_missing(self):
        # Asymmetric cell (row != col): a row/col transposition anywhere in the path
        # (sync.py does none itself, but this pins the payload shape regardless) would
        # show up as a wrong [r, c] pair instead of silently matching on (3, 3).
        expected = board_with({(2, 9): 1})
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        self._established(sm, expected)

        gone = empty_board()
        seen = []
        for i in range(40):  # 40 frames over 8 seconds
            seen.extend(e for e in sm.update(observed_board=gone, timestamp=1.0 + i * 0.2))
        illegal = [e for e in seen if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert illegal
        assert [2, 9] in [[r, c] for r, c, _ in illegal[0].data["missing"]]

    def test_elapsed_time_alone_is_not_enough(self):
        """Two frames 10 seconds apart is what a long occlusion looks like from the
        sync machine's side, because moving frames are not fed at all."""
        expected = board_with({(3, 3): 1})
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        self._established(sm, expected)

        gone = empty_board()
        sm.update(observed_board=gone, timestamp=1.0)
        events = sm.update(observed_board=gone, timestamp=11.0)
        assert SyncEventType.ILLEGAL_CHANGE not in [e.type for e in events]

    def test_extra_stone_still_reports_fast(self):
        """The extra-stone path is unchanged: an extra stone is immediately actionable."""
        expected = empty_board()
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        extra = board_with({(3, 3): 1})

        seen = []
        for i in range(6):
            seen.extend(sm.update(observed_board=extra, timestamp=float(i) * 0.2))
        assert [e for e in seen if e.type == SyncEventType.ILLEGAL_CHANGE]

    def test_held_missing_does_not_thrash_state_back_to_synced(self):
        """The honest description of the held_missing early-return: NOT "it blocks the
        versioned ack" (that ack was already unreachable — 4e's diff_count == 0 gate is
        false by definition whenever a cell is missing, with or without this block; a
        prior version of this test asserted that and was vacuous, passing unchanged even
        with the held_missing block deleted). What the block actually guards is
        SyncState itself: pre-Task-6, a held-missing frame fell through to 4e, which
        unconditionally sets self._state = SYNCED and — if the state wasn't already
        SYNCED — emits a bare (unversioned) SYNCED event, exactly what
        /api/vision-status's polled sync_state shows the user. This reproduces the
        review's sequence: reach MISMATCH_WARNING via an unrelated extra stone, then on
        the very next frame that extra stone is gone but a DIFFERENT live stone is
        (freshly, still-held) missing. The state must stay MISMATCH_WARNING and no bare
        SYNCED event may be emitted."""
        expected = board_with({(2, 9): 1})  # the stone that will later go missing
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        self._established(sm, expected)

        # An unrelated extra stone at (7, 7) forces MISMATCH_WARNING on a single frame.
        with_extra = board_with({(2, 9): 1, (7, 7): 1})
        sm.update(observed_board=with_extra, timestamp=1.0)
        assert sm.state == SyncState.MISMATCH_WARNING

        # Next frame: the extra stone is gone, but (2, 9) — present a moment ago — is
        # now missing for the first time (freshly held, nowhere near ripe).
        gone = empty_board()
        events = sm.update(observed_board=gone, timestamp=1.2)

        assert sm.state == SyncState.MISMATCH_WARNING  # must NOT snap back to SYNCED
        bare_synced = [e for e in events if e.type == SyncEventType.SYNCED and not e.data]
        assert bare_synced == []

    def test_a_stone_that_comes_back_restarts_its_hold(self):
        """Pins the prune of `_missing_since` for cells not missing THIS frame.

        Without it the hold entry is never discarded, so a cell that has ever been
        briefly invisible keeps its ORIGINAL first-seen timestamp and its accumulated
        frame count. Every later absence of that cell is then born already ripe — L4 is
        silently defeated for exactly the flickering cell it exists for, and the second
        blink of a stone an arm passes over is reported as a missing stone.

        Mutation-proven: deleting the `for cell in list(self._missing_since): if cell not
        in seen_missing: del ...` loop fires ILLEGAL_CHANGE inside the 10 frames below
        (the stale entry is 19s old and reaches the frame count on the 4th), where the
        shipped code is still 1.8s into a 7.0s hold.
        """
        expected = board_with({(2, 9): 1})
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        self._established(sm, expected)

        gone = empty_board()
        sm.update(observed_board=gone, timestamp=1.0)  # one blink: hold entry created
        sm.update(observed_board=expected, timestamp=1.2)  # visible again -> entry must go

        seen = []
        for i in range(10):  # a second occlusion 19s later, only 1.8s long
            seen += sm.update(observed_board=gone, timestamp=20.0 + i * 0.2)
        assert SyncEventType.ILLEGAL_CHANGE not in [e.type for e in seen]

    def test_board_reacquired_is_not_delayed_by_a_held_missing_stone(self):
        """L4 must not make the board itself look lost for longer than it was.

        A displaced board that comes back with one stone under a resting hand reaches
        the held_missing branch on its first visible frame. That branch used to return
        without touching SyncState, leaving BOARD_LOST set — and update()'s recovery test
        is `was_board_lost and state != BOARD_LOST`, so BOARD_REACQUIRED was withheld for
        up to missing_hold_seconds (measured: t+7.5s against t+2.5s before L4). For that
        window /api/vision-status kept saying board_lost, and gating.should_detect_moves
        excludes board_lost, so monitor-mode move detection stayed shut too.

        Recovery is a BOARD-level fact and this frame proves it: corners were found, the
        whole board compared, and 4b did not re-declare it lost. The cell-level hold is
        a separate clock and must keep running — the second half of this test is what
        says the fix did not simply disable L4.
        """
        expected = board_with({(3, 3): 1, (10, 10): 1})
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        self._established(sm, expected)
        sm.update(observed_board=None, board_detected=False, timestamp=0.2)
        assert sm.state == SyncState.BOARD_LOST

        occluded = board_with({(3, 3): 1})  # (10,10) is under a hand
        events = sm.update(observed_board=occluded, timestamp=0.5)

        assert [e.type for e in events] == [SyncEventType.BOARD_REACQUIRED]
        assert sm.state != SyncState.BOARD_LOST
        # ...and the occluded cell is still only HELD: no missing report yet, because the
        # 7s hold restarted with this frame.
        seen = []
        for i in range(10):  # 2 more seconds of the same occlusion
            seen += sm.update(observed_board=occluded, timestamp=1.0 + i * 0.2)
        assert SyncEventType.ILLEGAL_CHANGE not in [e.type for e in seen]

    def test_reset_clears_the_missing_hold(self):
        expected = board_with({(3, 3): 1})
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        self._established(sm, expected)
        gone = empty_board()
        for i in range(6):
            sm.update(observed_board=gone, timestamp=1.0 + i * 0.2)

        sm.reset(expected)
        # The hold restarts from scratch: 6 more frames, still inside the window.
        for i in range(6):
            events = sm.update(observed_board=gone, timestamp=3.0 + i * 0.2)
            assert SyncEventType.ILLEGAL_CHANGE not in [e.type for e in events]

    def test_frame_count_condition_delays_ripening_after_a_long_gap(self):
        """Pins D5's frame-count half of the ripeness gate (`entry[1] >=
        illegal_change_frames`), which every other test in this class cannot
        distinguish from "deleted" — see the comment at that condition in sync.py.

        The two halves normally go ripe together because real frames arrive fast
        relative to missing_hold_seconds. They diverge only when a long gap (motion
        occlusion — gating.py does not feed moving frames at all) is immediately
        followed by several quick frames: wall-clock alone would already be satisfied
        on the 2nd OBSERVED frame (elapsed since the 1st exceeds missing_hold_seconds),
        while the frame-count half is not satisfied until the 5th. Deleting the
        frame-count half would let the pre-existing stability debounce start
        accumulating 3 frames earlier, firing ILLEGAL_CHANGE by the 6th observation
        instead of needing (as here) 9. This test stops at 6 and asserts nothing has
        fired — which only holds with the frame-count half in place."""
        expected = board_with({(4, 12): 1})
        sm = self._synced(expected, missing_hold_seconds=7.0, illegal_change_frames=5)
        self._established(sm, expected)

        gone = empty_board()
        sm.update(observed_board=gone, timestamp=1.0)  # 1st observation: entry[1] = 1
        # 8s gap (an occlusion gating.py did not feed frames through): wall-clock alone
        # is already past missing_hold_seconds (7.0) by the 2nd observation.
        events = sm.update(observed_board=gone, timestamp=9.0)  # entry[1] = 2
        assert SyncEventType.ILLEGAL_CHANGE not in [e.type for e in events]
        # 4 more quick observations (entry[1] reaches 6): the debounce, if it had
        # already started at observation 2 (the mutant), would fire by now.
        seen = []
        for i in range(4):
            seen += sm.update(observed_board=gone, timestamp=9.0 + (i + 1) * 0.05)
        assert SyncEventType.ILLEGAL_CHANGE not in [e.type for e in seen]


def test_recovery_id_rearms_unchanged_exact_ack_without_invalidating_confirmed_token():
    sm = SyncStateMachine(board_size=19)
    sm.reset(empty_board())
    sm.set_expected_board(empty_board(), expected_node_id=16)
    sm.update(empty_board())
    from katrain.vision.ipc import ConfirmedMove

    marker = ConfirmedMove(row=0, col=0, color=BLACK)
    sm._confirmed_move = marker
    sm.set_expected_board(empty_board(), expected_node_id=16, recovery_id="restore")
    assert sm._confirmed_move is marker
    assert sm.update(empty_board()) == [
        SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 16, "recovery_id": "restore"})
    ]
    assert sm.update(empty_board()) == []


def test_recovery_ack_excludes_placement_pending_and_tracks_new_target():
    sm = SyncStateMachine(board_size=19)
    sm.reset(empty_board())
    expected = board_with({(3, 3): BLACK})
    sm.set_expected_board(expected, expected_node_id=16, recovery_id="restore")
    assert not any(e.data.get("recovery_id") for e in sm.update(empty_board()))
    expected[4, 4] = WHITE
    sm.set_expected_board(expected, expected_node_id=17, recovery_id="restore")
    assert sm.update(expected) == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 17, "recovery_id": "restore"})]


def test_recovery_rearms_exact_ack_for_changed_board_at_same_node():
    sm = SyncStateMachine(board_size=19)
    expected = empty_board()
    sm.reset(expected)
    sm.set_expected_board(expected, expected_node_id=16, recovery_id="restore")
    assert sm.update(expected)[0].data["recovery_id"] == "restore"
    expected = board_with({(3, 3): BLACK})
    sm.set_expected_board(expected, expected_node_id=16, recovery_id="restore")
    assert sm.update(expected) == [SyncEvent(SyncEventType.SYNCED, {"expected_node_id": 16, "recovery_id": "restore"})]


class TestSyncStateMachineRecoverWhilePaused:
    def _lost_machine(self, expected: np.ndarray, *, prev_expected: np.ndarray | None = None, **kwargs):
        sm = SyncStateMachine(board_size=19, **kwargs)
        sm.bind()
        sm.confirm_pose_lock()
        if prev_expected is not None:
            sm.set_expected_board(prev_expected)
            sm.update(prev_expected.copy(), mean_confidence=0.95, timestamp=100.0)
        sm.set_expected_board(expected)
        events = sm.update(None, mean_confidence=0.0, board_detected=False, timestamp=101.0)
        assert sm.state == SyncState.BOARD_LOST
        assert [e.type for e in events] == [SyncEventType.BOARD_LOST]
        return sm

    def _degraded_machine(self, expected: np.ndarray, *, prev_expected: np.ndarray | None = None, **kwargs):
        sm = SyncStateMachine(board_size=19, degraded_enter_seconds=10.0, degraded_exit_seconds=5.0, **kwargs)
        sm.bind()
        sm.confirm_pose_lock()
        if prev_expected is not None:
            sm.set_expected_board(prev_expected)
            sm.update(prev_expected.copy(), mean_confidence=0.95, timestamp=100.0)
        sm.set_expected_board(expected)
        obs = prev_expected.copy() if prev_expected is not None else expected.copy()
        sm.update(obs, mean_confidence=0.2, timestamp=101.0)
        events = sm.update(obs, mean_confidence=0.2, timestamp=112.0)
        assert sm.state == SyncState.DEGRADED
        assert [e.type for e in events] == [SyncEventType.DEGRADED]
        return sm

    def test_recover_while_paused_exits_board_lost_on_clean_or_placement_pending_board(self):
        # Clean exact match
        expected = board_with({(3, 3): BLACK, (15, 15): WHITE})
        sm = self._lost_machine(expected)
        events = sm.recover_while_paused(expected.copy(), mean_confidence=0.9, board_detected=True, timestamp=102.0)
        assert sm.state == SyncState.SYNCED
        assert sm._deferred_synced_emit is True
        assert [e.type for e in events] == [SyncEventType.BOARD_REACQUIRED]

        # Single placement_pending AI move (like White 114 at (1, 3)W)
        prev = board_with({(3, 3): BLACK, (15, 15): WHITE})
        nxt = board_with({(3, 3): BLACK, (15, 15): WHITE, (1, 3): WHITE})
        sm2 = self._lost_machine(nxt, prev_expected=prev)
        events2 = sm2.recover_while_paused(prev.copy(), mean_confidence=0.9, board_detected=True, timestamp=102.0)
        assert sm2.state == SyncState.SYNCED
        assert sm2._deferred_synced_emit is True
        assert [e.type for e in events2] == [SyncEventType.BOARD_REACQUIRED]

    def test_recover_while_paused_exits_board_lost_without_spurious_illegal_or_capture_events(self):
        # Case A: 1 unexpected stone (e.g. PAUSE_REASON_AWAITING_REMOVAL)
        expected = board_with({(3, 3): BLACK})
        sm = self._lost_machine(expected)
        sm._claimed_points.add((9, 9, BLACK))
        observed_extra = board_with({(3, 3): BLACK, (4, 4): WHITE})
        events = sm.recover_while_paused(observed_extra, mean_confidence=0.9, board_detected=True, timestamp=102.0)
        assert sm.state == SyncState.MISMATCH_WARNING
        assert [e.type for e in events] == [SyncEventType.BOARD_REACQUIRED]
        assert sm._pending_captures == []
        assert (9, 9, BLACK) in sm._claimed_points

        # Case B: removal_needed capture stones with empty _pending_captures and < board_lost_threshold
        prev = board_with({(3, 3): BLACK, (5, 5): WHITE})
        after_cap = board_with({(3, 3): BLACK})
        sm2 = self._lost_machine(after_cap, prev_expected=prev)
        assert sm2._pending_captures == []
        events2 = sm2.recover_while_paused(prev.copy(), mean_confidence=0.9, board_detected=True, timestamp=102.0)
        assert sm2.state == SyncState.MISMATCH_WARNING
        assert [e.type for e in events2] == [SyncEventType.BOARD_REACQUIRED]
        assert sm2._pending_captures == []

    def test_recover_while_paused_preserves_existing_capture_pending_and_unpaused_clears_captures(self):
        sm = SyncStateMachine(board_size=19)
        sm.bind()
        sm.confirm_pose_lock()
        with_stone = board_with({(5, 5): BLACK})
        sm.set_expected_board(with_stone)
        sm.update(with_stone.copy(), mean_confidence=0.95, timestamp=100.0)

        without_stone = empty_board()
        sm.set_expected_board(without_stone)
        cap_events = sm.update(with_stone.copy(), mean_confidence=0.95, timestamp=101.0)
        assert sm.state == SyncState.CAPTURE_PENDING
        assert [e.type for e in cap_events] == [SyncEventType.CAPTURE_PENDING]
        assert sm._pending_captures == [(5, 5, BLACK)]

        # Transient board loss while CAPTURE_PENDING
        lost_events = sm.update(None, mean_confidence=0.0, board_detected=False, timestamp=102.0)
        assert sm.state == SyncState.BOARD_LOST
        assert [e.type for e in lost_events] == [SyncEventType.BOARD_LOST]

        # Recover while paused on clean board: must preserve CAPTURE_PENDING & _pending_captures
        rec_events = sm.recover_while_paused(without_stone.copy(), mean_confidence=0.95, timestamp=103.0)
        assert sm.state == SyncState.CAPTURE_PENDING
        assert sm._pending_captures == [(5, 5, BLACK)]
        assert [e.type for e in rec_events] == [SyncEventType.BOARD_REACQUIRED]

        # Next unpaused update emits CAPTURES_CLEARED
        unpaused_events = sm.update(without_stone.copy(), mean_confidence=0.95, timestamp=104.0)
        assert SyncEventType.CAPTURES_CLEARED in [e.type for e in unpaused_events]
        assert sm.state == SyncState.SYNCED

    def test_recover_while_paused_deferred_synced_edge_fires_on_first_unpaused_update(self):
        expected = board_with({(3, 3): BLACK})
        sm = self._lost_machine(expected)
        assert sm._pending_expected_node_id is None

        rec_events = sm.recover_while_paused(expected.copy(), mean_confidence=0.95, timestamp=102.0)
        assert sm.state == SyncState.SYNCED
        assert [e.type for e in rec_events] == [SyncEventType.BOARD_REACQUIRED]
        assert SyncEventType.SYNCED not in [e.type for e in rec_events]

        # First unpaused update emits SYNCED once
        first_unpaused = sm.update(expected.copy(), mean_confidence=0.95, timestamp=103.0)
        assert [e.type for e in first_unpaused] == [SyncEventType.SYNCED]
        # Second unpaused update emits nothing
        second_unpaused = sm.update(expected.copy(), mean_confidence=0.95, timestamp=104.0)
        assert second_unpaused == []

    def test_recover_while_paused_stays_board_lost_when_displaced_occluded_or_low_conf(self):
        expected = empty_board()
        sm = self._lost_machine(expected, board_lost_threshold=10)

        # board_detected=False
        assert (
            sm.recover_while_paused(expected.copy(), mean_confidence=0.95, board_detected=False, timestamp=102.0) == []
        )
        assert sm.state == SyncState.BOARD_LOST

        # observed_board is None
        assert sm.recover_while_paused(None, mean_confidence=0.95, board_detected=True, timestamp=103.0) == []
        assert sm.state == SyncState.BOARD_LOST

        # low confidence (< _degraded_confidence = 0.35)
        assert sm.recover_while_paused(expected.copy(), mean_confidence=0.2, board_detected=True, timestamp=104.0) == []
        assert sm.state == SyncState.BOARD_LOST

        # displaced board (>= board_lost_threshold unexpected)
        displaced = board_with({(i, 0): BLACK for i in range(12)})
        assert sm.recover_while_paused(displaced, mean_confidence=0.95, board_detected=True, timestamp=105.0) == []
        assert sm.state == SyncState.BOARD_LOST

        # large missing group stays BOARD_LOST without legal_capture_exempt, recovers with it
        white_12 = {(r, c) for r in range(4, 7) for c in range(4, 8)}
        full = board_with({cell: WHITE for cell in white_12})
        sm2 = self._lost_machine(full, prev_expected=full, board_lost_threshold=10)
        after_lift = empty_board()
        assert sm2.recover_while_paused(after_lift, mean_confidence=0.95, board_detected=True, timestamp=106.0) == []
        assert sm2.state == SyncState.BOARD_LOST

        rec = sm2.recover_while_paused(
            after_lift,
            mean_confidence=0.95,
            board_detected=True,
            timestamp=107.0,
            legal_capture_exempt=white_12,
        )
        assert [e.type for e in rec] == [SyncEventType.BOARD_REACQUIRED]
        assert sm2.state == SyncState.MISMATCH_WARNING

    def test_recover_while_paused_resumes_setup_in_progress_when_target_board_set(self):
        # >= 12 stones on target/observed while _expected_board is empty (zeros):
        # board_lost_threshold=10 would falsely block if _classify_board_diffs ran.
        target = board_with({(r, c): BLACK if (r + c) % 2 == 0 else WHITE for r in range(3) for c in range(4)})
        assert np.count_nonzero(target) == 12

        # Case A: BOARD_LOST -> SETUP_IN_PROGRESS
        sm = SyncStateMachine(board_size=19, board_lost_threshold=10)
        sm.bind()
        sm.confirm_pose_lock()
        sm.enter_setup_mode(target, setup_id="p1")
        assert np.count_nonzero(sm._expected_board) == 0
        sm.update(None, mean_confidence=0.0, board_detected=False, timestamp=100.0)
        assert sm.state == SyncState.BOARD_LOST

        events = sm.recover_while_paused(target.copy(), mean_confidence=0.9, board_detected=True, timestamp=101.0)
        assert sm.state == SyncState.SETUP_IN_PROGRESS
        assert [e.type for e in events] == [SyncEventType.BOARD_REACQUIRED]
        # Did NOT run _check_setup (no SETUP_PROGRESS / SETUP_COMPLETE, _target_board intact)
        assert sm._target_board is not None

        # Case B: DEGRADED -> SETUP_IN_PROGRESS after hysteresis
        sm2 = SyncStateMachine(
            board_size=19,
            board_lost_threshold=10,
            degraded_enter_seconds=10.0,
            degraded_exit_seconds=5.0,
        )
        sm2.bind()
        sm2.confirm_pose_lock()
        sm2.enter_setup_mode(target, setup_id="p2")
        # Pass an incomplete board during the low-confidence window so setup does not complete before DEGRADED.
        partial = target.copy()
        partial[0, 0] = EMPTY
        sm2.update(partial, mean_confidence=0.2, timestamp=200.0)
        sm2.update(partial, mean_confidence=0.2, timestamp=211.0)
        assert sm2.state == SyncState.DEGRADED
        assert sm2._target_board is not None

        # Starts hysteresis timer
        assert sm2.recover_while_paused(target.copy(), mean_confidence=0.8, timestamp=212.0) == []
        assert sm2.state == SyncState.DEGRADED
        # Dropout resets hysteresis timer
        assert sm2.recover_while_paused(None, mean_confidence=0.0, board_detected=False, timestamp=215.0) == []
        assert sm2._degraded_recovery_start is None
        # Restart hysteresis and complete
        assert sm2.recover_while_paused(target.copy(), mean_confidence=0.8, timestamp=216.0) == []
        assert sm2.recover_while_paused(target.copy(), mean_confidence=0.8, timestamp=220.0) == []
        events2 = sm2.recover_while_paused(target.copy(), mean_confidence=0.8, timestamp=221.0)
        assert sm2.state == SyncState.SETUP_IN_PROGRESS
        assert [e.type for e in events2] == [SyncEventType.BOARD_REACQUIRED]
        assert sm2._target_board is not None

    def test_recover_while_paused_degraded_hysteresis_resets_on_dropout_or_displaced_board(self):
        expected = board_with({(3, 3): BLACK})
        sm = self._degraded_machine(expected)

        # Start recovery timer at t=200
        assert sm.recover_while_paused(expected.copy(), mean_confidence=0.8, timestamp=200.0) == []
        assert sm._degraded_recovery_start == 200.0

        # board_detected=False resets timer
        assert (
            sm.recover_while_paused(expected.copy(), mean_confidence=0.8, board_detected=False, timestamp=203.0) == []
        )
        assert sm._degraded_recovery_start is None

        # Restart, then observed_board=None resets timer
        assert sm.recover_while_paused(expected.copy(), mean_confidence=0.8, timestamp=210.0) == []
        assert sm.recover_while_paused(None, mean_confidence=0.8, board_detected=True, timestamp=213.0) == []
        assert sm._degraded_recovery_start is None

        # Restart, then low conf (<= 0.45) resets timer
        assert sm.recover_while_paused(expected.copy(), mean_confidence=0.8, timestamp=220.0) == []
        assert sm.recover_while_paused(expected.copy(), mean_confidence=0.45, timestamp=223.0) == []
        assert sm._degraded_recovery_start is None

        # Restart, then displaced board resets timer
        displaced = board_with({(i, 0): WHITE for i in range(12)})
        assert sm.recover_while_paused(expected.copy(), mean_confidence=0.8, timestamp=230.0) == []
        assert sm.recover_while_paused(displaced, mean_confidence=0.95, timestamp=234.0) == []
        assert sm._degraded_recovery_start is None

        # Complete hysteresis on exact match (diff_count == 0) -> SYNCED, _deferred_synced_emit = False
        assert sm.recover_while_paused(expected.copy(), mean_confidence=0.8, timestamp=240.0) == []
        events_clean = sm.recover_while_paused(expected.copy(), mean_confidence=0.8, timestamp=245.0)
        assert sm.state == SyncState.SYNCED
        assert sm._deferred_synced_emit is False
        assert [e.type for e in events_clean] == [SyncEventType.SYNCED]

        # DEGRADED -> placement_pending-only (diff_count > 0) -> SYNCED, _deferred_synced_emit=True, BOARD_REACQUIRED
        prev = board_with({(3, 3): BLACK})
        nxt = board_with({(3, 3): BLACK, (1, 3): WHITE})
        sm_pp = self._degraded_machine(nxt, prev_expected=prev)
        assert sm_pp.recover_while_paused(prev.copy(), mean_confidence=0.8, timestamp=300.0) == []
        events_pp = sm_pp.recover_while_paused(prev.copy(), mean_confidence=0.8, timestamp=305.0)
        assert sm_pp.state == SyncState.SYNCED
        assert sm_pp._deferred_synced_emit is True
        assert [e.type for e in events_pp] == [SyncEventType.BOARD_REACQUIRED]

        # DEGRADED -> _monitor_accepted-only (diff_count > 0) -> SYNCED, _deferred_synced_emit=True, BOARD_REACQUIRED
        sm_mon = self._degraded_machine(expected)
        sm_mon.accept_monitor_move(6, 6, WHITE)
        obs_mon = board_with({(3, 3): BLACK, (6, 6): WHITE})
        assert sm_mon.recover_while_paused(obs_mon, mean_confidence=0.8, timestamp=310.0) == []
        events_mon = sm_mon.recover_while_paused(obs_mon, mean_confidence=0.8, timestamp=315.0)
        assert sm_mon.state == SyncState.SYNCED
        assert sm_mon._deferred_synced_emit is True
        assert [e.type for e in events_mon] == [SyncEventType.BOARD_REACQUIRED]

        # DEGRADED -> <10 unexpected/missing/removal diffs -> MISMATCH_WARNING, BOARD_REACQUIRED
        sm_mis = self._degraded_machine(expected)
        obs_extra = board_with({(3, 3): BLACK, (7, 7): WHITE})
        assert sm_mis.recover_while_paused(obs_extra, mean_confidence=0.8, timestamp=320.0) == []
        events_mis = sm_mis.recover_while_paused(obs_extra, mean_confidence=0.8, timestamp=325.0)
        assert sm_mis.state == SyncState.MISMATCH_WARNING
        assert [e.type for e in events_mis] == [SyncEventType.BOARD_REACQUIRED]

    def test_recover_while_paused_is_noop_for_non_lost_states(self):
        board = empty_board()
        for target_state in (
            SyncState.UNBOUND,
            SyncState.CALIBRATING,
            SyncState.SYNCED,
            SyncState.MISMATCH_WARNING,
            SyncState.CAPTURE_PENDING,
        ):
            sm = SyncStateMachine(board_size=19)
            sm._state = target_state
            assert sm.recover_while_paused(board.copy(), mean_confidence=0.95, timestamp=100.0) == []
            assert sm.state == target_state
