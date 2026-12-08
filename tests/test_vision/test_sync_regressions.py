"""Regressions for the physical-tsumego "已匹配 0/17" / mid-setup LED-death bug.

Root cause chain (confirmed from live board DIAG logs, 2026-07-08):
  1. ILLEGAL_CHANGE / CAPTURE_PENDING event `positions` were built straight from
     ``np.where`` → numpy ``int64``. The /ws/vision send loop does ``json.dumps``,
     which rejects numpy scalars → the socket handler raised and the WebSocket
     died. Every later vision event went to 0 clients, so the kiosk froze at
     "已匹配 0/17" and the LEDs (cleared on WS drop) never came back.
  2. A single-frame BOARD_LOST during setup (a hand occluding a corner while
     placing stones) exited SETUP_IN_PROGRESS on reacquire, so subsequently
     placed stones were reported as ILLEGAL_CHANGE instead of SETUP_PROGRESS.
"""

import json

import numpy as np

from katrain.vision.board_state import BLACK, WHITE
from katrain.vision.sync import SyncEventType, SyncState, SyncStateMachine


def empty_board(size: int = 19) -> np.ndarray:
    return np.zeros((size, size), dtype=int)


def board_with(stones: dict, size: int = 19) -> np.ndarray:
    board = empty_board(size)
    for (r, c), color in stones.items():
        board[r, c] = color
    return board


def _synced_machine(**kwargs) -> SyncStateMachine:
    m = SyncStateMachine(**kwargs)
    m.bind()
    m.confirm_pose_lock()  # → SYNCED, expected board = empty
    return m


def _all_ints(positions) -> bool:
    return all(isinstance(v, int) and not isinstance(v, np.generic) for pos in positions for v in pos)


class TestVisionEventJsonSafety:
    def test_illegal_change_positions_are_json_serializable(self):
        m = _synced_machine(illegal_change_frames=3)
        observed = board_with({(6, 17): BLACK})  # unexpected stone (col 17 = a np.int64 in the log)
        events = []
        for _ in range(3):
            events = m.update(observed)
        illegal = [e for e in events if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert illegal, "expected ILLEGAL_CHANGE after a stable unexpected stone"
        # THE regression: numpy int64 in positions crashes json.dumps → kills /ws/vision.
        json.dumps(illegal[0].data)
        assert _all_ints(illegal[0].data["positions"])

    def test_capture_pending_positions_are_json_serializable(self):
        # Digital-authority semantics (post-develop merge): CAPTURE_PENDING is an ACTUAL
        # digital capture — a synced stone that the engine removes while the physical
        # stone is still on the board. (A newly-expected-but-unplaced stone is
        # placement_pending, not capture.) col 17 is the np.int64 that crashed json.dumps.
        m = _synced_machine()
        with_stone = board_with({(6, 17): BLACK})
        m.set_expected_board(with_stone)
        m.update(with_stone.copy())  # placed digitally + physically → SYNCED
        m.set_expected_board(empty_board())  # engine captures it…
        events = m.update(with_stone.copy())  # …but the physical stone lingers → capture
        captures = [e for e in events if e.type == SyncEventType.CAPTURE_PENDING]
        assert captures, "expected CAPTURE_PENDING when a synced stone is digitally captured"
        # THE regression: numpy int64 in positions crashes json.dumps → kills /ws/vision.
        json.dumps(captures[0].data)
        assert _all_ints(captures[0].data["positions"])


class TestSetupSurvivesBoardLost:
    def test_board_lost_then_reacquired_resumes_setup(self):
        target = board_with({(6, 17): BLACK, (5, 5): WHITE})
        m = _synced_machine()
        m.enter_setup_mode(target)
        assert m.state == SyncState.SETUP_IN_PROGRESS

        # Hand reaches over the board to place a stone → a corner is briefly lost.
        m.update(None, board_detected=False)
        assert m.state == SyncState.BOARD_LOST

        # Board reacquired with one target stone placed: must resume setup, NOT
        # drop to compare mode (which reports placed stones as ILLEGAL_CHANGE).
        events = m.update(board_with({(6, 17): BLACK}), board_detected=True)
        assert m.state == SyncState.SETUP_IN_PROGRESS
        types = {e.type for e in events}
        assert SyncEventType.SETUP_PROGRESS in types
        assert SyncEventType.ILLEGAL_CHANGE not in types


class TestBoardLossEpisodes:
    def test_repeated_displaced_board_does_not_reacquire_until_reading_recovers(self):
        m = _synced_machine()
        displaced = board_with({(row, 0): BLACK for row in range(12)})

        events = m.update(displaced)
        assert [event.type for event in events] == [SyncEventType.BOARD_LOST]

        for _ in range(5):
            assert m.update(displaced) == []
            assert m.state == SyncState.BOARD_LOST

        recovered = m.update(empty_board())
        assert [event.type for event in recovered].count(SyncEventType.BOARD_REACQUIRED) == 1
        assert m.state == SyncState.SYNCED
        assert m.update(empty_board()) == []

    def test_visible_but_still_displaced_board_does_not_end_camera_loss(self):
        m = _synced_machine()
        m.update(None, board_detected=False)

        displaced = board_with({(row, 0): BLACK for row in range(12)})
        assert m.update(displaced, board_detected=True) == []
        assert m.state == SyncState.BOARD_LOST

    def test_large_digital_capture_requests_removal_without_losing_board(self):
        m = _synced_machine()
        captured_stones = board_with({(row, 0): BLACK for row in range(12)})
        m.set_expected_board(captured_stones)
        m.update(captured_stones)
        m.set_expected_board(empty_board())

        events = m.update(captured_stones)
        assert [event.type for event in events] == [SyncEventType.CAPTURE_PENDING]
        assert len(events[0].data["positions"]) == 12
        assert m.state == SyncState.CAPTURE_PENDING
        assert m.update(captured_stones) == []
        assert SyncEventType.CAPTURES_CLEARED in {event.type for event in m.update(empty_board())}

    def test_digital_setup_changes_do_not_count_as_displacement(self):
        m = _synced_machine()
        m.set_expected_board(board_with({(row, 0): BLACK for row in range(12)}))

        assert m.update(empty_board()) == []
        assert m.state == SyncState.SYNCED


def test_confirmed_owner_preserves_raw_maturity_and_cannot_be_rebought():
    from katrain.vision.ipc import ConfirmedMove
    from katrain.vision.sync import SyncStateMachine, SyncEventType

    sync = SyncStateMachine()
    sync.bind()
    sync.confirm_pose_lock()
    board = np.zeros((19, 19), dtype=int)
    board[3, 3] = 1
    move = ConfirmedMove(3, 3, 1, observation_seq=9, binding_epoch=2, expected_revision=7)
    assert sync.claim_confirmed_move(move, board)
    for _ in range(5):
        assert not sync.update(board)
    assert sync._mismatch_count == 5
    assert not sync.release_confirmed_move((2, 7, 8))
    assert sync.release_confirmed_move(move.token)
    assert not sync.claim_confirmed_move(ConfirmedMove(3, 3, 1, 10, 2, 7), board)
    events = sync.update(board)
    assert events[0].type == SyncEventType.ILLEGAL_CHANGE
    assert events[0].data == {"positions": [(3, 3, 1)], "missing": [], "actionable": True}


def test_confirmed_owner_leaves_other_extra_and_color_change_actionable():
    from katrain.vision.ipc import ConfirmedMove
    from katrain.vision.sync import SyncStateMachine, SyncEventType

    sync = SyncStateMachine()
    sync.bind()
    sync.confirm_pose_lock()
    board = np.zeros((19, 19), dtype=int)
    board[3, 3] = 1
    move = ConfirmedMove(3, 3, 1, 9, 2, 7)
    assert sync.claim_confirmed_move(move, board)
    board[4, 4] = 2
    for _ in range(5):
        events = sync.update(board)
    assert events[0].data["positions"] == [(4, 4, 2)]
    board[3, 3] = 2
    for _ in range(5):
        events = sync.update(board)
    assert events[0].type == SyncEventType.ILLEGAL_CHANGE
    assert (3, 3, 2) in events[0].data["positions"]


def test_legacy_zero_token_never_owns_a_difference():
    from katrain.vision.ipc import ConfirmedMove
    from katrain.vision.sync import SyncStateMachine

    sync = SyncStateMachine()
    board = np.zeros((19, 19), dtype=int)
    board[3, 3] = 1
    assert not sync.claim_confirmed_move(ConfirmedMove(3, 3, 1), board)


def test_owned_extra_does_not_mask_mature_missing_capture_or_board_lost():
    from katrain.vision.ipc import ConfirmedMove
    from katrain.vision.sync import SyncStateMachine, SyncEventType

    sync = SyncStateMachine(missing_hold_seconds=7)
    sync.bind()
    sync.confirm_pose_lock()
    expected = np.zeros((19, 19), dtype=int)
    expected[1, 1] = 1
    sync.set_expected_board(expected)
    sync.update(expected, timestamp=-1)
    observed = np.zeros((19, 19), dtype=int)
    observed[3, 3] = 1
    sync.claim_confirmed_move(ConfirmedMove(3, 3, 1, 9, 2, 7), observed)
    for t in range(12):
        events = sync.update(observed, timestamp=t)
    assert events[0].type == SyncEventType.ILLEGAL_CHANGE
    assert events[0].data["positions"] == []
    assert events[0].data["missing"] == [(1, 1, 1)]
    observed[:4, :4] = 2
    assert sync.update(observed)[0].type == SyncEventType.BOARD_LOST

    sync.reset(expected)
    sync.set_expected_board(np.zeros((19, 19), dtype=int))
    observed = expected.copy()
    observed[3, 3] = 1
    sync.claim_confirmed_move(ConfirmedMove(3, 3, 1, 10, 2, 8), observed)
    assert sync.update(observed)[0].type == SyncEventType.CAPTURE_PENDING


def test_set_expected_board_force_rearm_clears_confirmed_and_claimed_on_unchanged_board():
    from katrain.vision.ipc import ConfirmedMove

    sync = _synced_machine()
    expected = empty_board()
    sync.set_expected_board(expected, expected_node_id=10)
    observed = board_with({(13, 5): BLACK})
    move = ConfirmedMove(row=13, col=5, color=BLACK, observation_seq=1992, binding_epoch=1, expected_revision=1)
    assert sync.claim_confirmed_move(move, observed) is True
    assert sync.release_confirmed_move(move.token) is True
    # Without force_rearm on unchanged board/node, re-claim is rejected
    assert not sync.claim_confirmed_move(
        ConfirmedMove(row=13, col=5, color=BLACK, observation_seq=1993, binding_epoch=1, expected_revision=1), observed
    )
    # With force_rearm=True on unchanged board/node, _claimed_points and _confirmed_move clear
    sync.set_expected_board(expected, expected_node_id=10, force_rearm=True)
    assert sync._claimed_points == set()
    assert sync.has_confirmed_move is False
    assert sync.claim_confirmed_move(
        ConfirmedMove(row=13, col=5, color=BLACK, observation_seq=1994, binding_epoch=1, expected_revision=1), observed
    )
    # force_rearm=True also invalidates an active un-released _confirmed_move when recovery_id is None
    sync.set_expected_board(expected, expected_node_id=10, force_rearm=True)
    assert sync.has_confirmed_move is False
    assert sync._claimed_points == set()


class TestSetExpectedBoardExitsSetupMode:
    def test_set_expected_board_exits_setup_in_progress_to_synced(self):
        sync = _synced_machine()
        target = board_with({(4, 17): BLACK})
        sync.enter_setup_mode(target, setup_id="s:place:1")
        assert sync.state == SyncState.SETUP_IN_PROGRESS
        assert sync._target_board is not None
        assert sync._setup_id == "s:place:1"

        # Frontend promotes past setup and pushes next expected board.
        next_expected = board_with({(4, 17): BLACK, (5, 2): WHITE})
        sync.set_expected_board(next_expected)

        assert sync.state == SyncState.SYNCED
        assert sync._target_board is None
        assert sync._setup_id is None
        assert np.array_equal(sync._expected_board, next_expected)

        events = sync.update(next_expected.copy())
        assert all(e.type != SyncEventType.SETUP_PROGRESS for e in events)
        assert sync.state == SyncState.SYNCED

    def test_set_expected_board_with_same_board_still_exits_setup(self):
        initial = board_with({(3, 3): BLACK})
        sync = _synced_machine()
        sync.set_expected_board(initial)
        sync.update(initial.copy())

        sync.enter_setup_mode(initial.copy(), setup_id="s:verify:2")
        assert sync.state == SyncState.SETUP_IN_PROGRESS

        sync.set_expected_board(initial.copy())
        assert sync.state == SyncState.SYNCED
        assert sync._target_board is None
        assert sync._setup_id is None

        events = sync.update(initial.copy())
        assert events == []

    def test_set_expected_board_after_board_lost_clears_setup_target(self):
        sync = _synced_machine()
        target = board_with({(3, 3): BLACK})
        sync.enter_setup_mode(target, setup_id="s:entry:1")
        sync.update(None, board_detected=False)
        assert sync.state == SyncState.BOARD_LOST

        sync.set_expected_board(target.copy())
        assert sync._target_board is None
        assert sync._setup_id is None

        events = sync.update(target.copy(), board_detected=True)
        assert sync.state == SyncState.SYNCED
        assert [e.type for e in events] == [SyncEventType.BOARD_REACQUIRED, SyncEventType.SYNCED]


class TestMonitorAcceptedSuppression:
    def test_accept_monitor_move_suppresses_illegal_change_without_owning_or_masking_diff_count(self):
        sync = _synced_machine(illegal_change_frames=3)
        sync.set_expected_board(empty_board(), expected_node_id=99)
        sync.accept_monitor_move(3, 3, BLACK)
        assert sync.has_confirmed_move is False

        observed = board_with({(3, 3): BLACK})
        for _ in range(6):
            events = sync.update(observed)
            assert all(e.type != SyncEventType.ILLEGAL_CHANGE for e in events)
            # diff_count remains unmasked (1 != 0), so versioned expected_node_id SYNCED ack never fires.
            assert not any(e.type == SyncEventType.SYNCED and e.data.get("expected_node_id") == 99 for e in events)
            assert sync.state == SyncState.SYNCED

        # Real unexpected stone at another cell still reports ILLEGAL_CHANGE without blaming (3, 3).
        observed_extra = board_with({(3, 3): BLACK, (4, 4): WHITE})
        illegal_events = []
        for _ in range(3):
            illegal_events = [e for e in sync.update(observed_extra) if e.type == SyncEventType.ILLEGAL_CHANGE]
        assert len(illegal_events) == 1
        assert illegal_events[0].data["positions"] == [(4, 4, WHITE)]

    def test_monitor_accepted_clears_on_removal_color_change_expected_setup_and_reset(self):
        sync = _synced_machine(illegal_change_frames=2)
        sync.accept_monitor_move(3, 3, BLACK)
        assert sync.update(board_with({(3, 3): BLACK})) == []

        # Removing the accepted stone prunes it so re-appearing without re-accept triggers ILLEGAL_CHANGE.
        assert sync.update(empty_board()) == []
        assert (3, 3) not in sync._monitor_accepted
        reappeared = board_with({(3, 3): BLACK})
        events = []
        for _ in range(2):
            events = sync.update(reappeared)
        assert [e.type for e in events] == [SyncEventType.ILLEGAL_CHANGE]

        # Color swap at (3, 3) prunes the old accepted stone and triggers ILLEGAL_CHANGE.
        sync.reset(empty_board())
        sync.accept_monitor_move(3, 3, BLACK)
        swapped = board_with({(3, 3): WHITE})
        events = []
        for _ in range(2):
            events = sync.update(swapped)
        assert [e.type for e in events] == [SyncEventType.ILLEGAL_CHANGE]
        assert events[0].data["positions"] == [(3, 3, WHITE)]

        # set_expected_board, enter_setup_mode, and reset all clear _monitor_accepted.
        sync.accept_monitor_move(5, 5, BLACK)
        sync.set_expected_board(empty_board())
        assert sync._monitor_accepted == {}

        sync.accept_monitor_move(5, 5, BLACK)
        sync.enter_setup_mode(empty_board(), setup_id="s:1")
        assert sync._monitor_accepted == {}

        sync.accept_monitor_move(5, 5, BLACK)
        sync.reset(empty_board())
        assert sync._monitor_accepted == {}
