"""Poller-level tests for `_handle_confirmed_move` (Task 7, review B5/M1/M4/m2).

Extracted from `_vision_move_poller` (server.py) specifically so this per-move
handling — turn-check, gateway dispatch, and the bounded engine-move recovery
state machine — can be driven directly with a mocked gateway/vision/tracker,
without running the actual infinite poll loop.
"""

import asyncio
import logging
import threading
from types import SimpleNamespace

import pytest

from katrain.vision.ipc import ConfirmedMove
from katrain.web.core.engine_recovery import EngineRecoveryConfig, EngineRecoveryTracker
from katrain.web.platforms.gateway import PlatformMoveRejectedError
from katrain.web.server import _handle_confirmed_move

BLACK, WHITE = 1, 2
log = logging.getLogger("test_vision_move_poller")


class FakeKatrain:
    def __init__(self, player_to_move="B"):
        self.plays = []
        self.live_player_to_move = player_to_move  # NEW: the *live* game's turn
        self.ai_ladder_commit_lock = threading.RLock()  # NEW: real WebKaTrain has this (interface.py:199)
        self.raise_on_next_player_to_move = None  # NEW: simulate a raising collaborator
        self._state = {
            "stones": [],
            "board_size": [19, 19],
            "player_to_move": player_to_move,
            "current_node_id": 5150,
        }

    def get_state(self):
        return self._state

    def next_player_to_move(self):  # NEW
        if self.raise_on_next_player_to_move is not None:
            raise self.raise_on_next_player_to_move
        return self.live_player_to_move

    def __call__(self, command, coords=None, **kwargs):
        if command == "play":
            self.plays.append(coords)


class FakeSession:
    def __init__(self, player_to_move="B"):
        self.katrain = FakeKatrain(player_to_move)
        self.last_state = {"player_to_move": player_to_move}
        self.lock = threading.Lock()


class FakeSessionManager:
    def __init__(self, sessions=None):
        self.sessions = sessions or {}
        self.broadcasts = []

    def get_session(self, session_id):
        if session_id not in self.sessions:
            raise KeyError(session_id)
        return self.sessions[session_id]

    def broadcast_to_session(self, session_id, payload):
        self.broadcasts.append((session_id, payload))


class FakeVision:
    def __init__(self):
        self.expected_pushes = []
        self.expected_node_ids = []
        self.detected_board = None  # NEW: None = "no usable observation"
        self.observation_seq = 0  # NEW: which observation `detected_board` came from
        self.raise_on_get_board_observation = None  # NEW: simulate a raising collaborator

    def set_expected_from_stones(self, stones, board_size=19, *, expected_node_id=None):
        self.expected_pushes.append(stones)
        self.expected_node_ids.append(expected_node_id)

    def get_board_observation(self):  # NEW
        if self.raise_on_get_board_observation is not None:
            raise self.raise_on_get_board_observation
        return self.detected_board, self.observation_seq


class FakeGateway:
    """is_platform_game=True by default; `outcomes` is a queue of either a plain
    value (success) or an Exception instance to raise, consumed FIFO across
    successive play_move calls."""

    def __init__(self, game_id="g1", outcomes=None, is_platform=True):
        self._game_id = game_id
        self._outcomes = list(outcomes or [])
        self.is_platform = is_platform
        self.calls = []

    def is_platform_game(self, session_id):
        return self.is_platform

    def get_game_id(self, session_id):
        return self._game_id

    async def play_move(self, session_id, col, row, user_id=0):
        self.calls.append((session_id, col, row))
        outcome = self._outcomes.pop(0) if self._outcomes else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class FakeOrchestrator:
    def __init__(self):
        self.entered = []
        self.cleared = 0

    def enter_engine_error(self, coords, token):
        self.entered.append((coords, token))

    def clear_engine_error(self):
        self.cleared += 1


def _app(session_manager, gateway=None, tracker=None, orchestrator="unset"):
    state = SimpleNamespace(session_manager=session_manager)
    if gateway is not None:
        state.platform_gateway = gateway
    if tracker is not None:
        state.engine_recovery = tracker
    if orchestrator != "unset":
        state.physical_play = orchestrator
    return SimpleNamespace(state=state)


def _move(col=3, row=3, color=BLACK):
    return ConfirmedMove(col=col, row=row, color=color)


class TestOutOfTurnAndSessionMissing:
    def test_rearm_forwards_current_node_id(self):
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="W")})
        app = _app(sm, gateway=FakeGateway())
        vision = FakeVision()

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(color=BLACK), log))

        assert vision.expected_node_ids == [5150]

    def test_out_of_turn_move_ignored_rearms_with_throttle(self):
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="W")})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(color=BLACK), log))

        assert delay == 0.5
        assert gateway.calls == []  # never reached the tunnel
        assert vision.expected_pushes  # re-armed

    def test_session_missing_clears_tracker_and_returns_no_delay(self):
        sm = FakeSessionManager({})  # "s1" not present -> get_session raises KeyError
        tracker = EngineRecoveryTracker()
        tracker.on_failure(game_id="g1", coords=(3, 3), reason="engine_error")
        app = _app(sm, gateway=FakeGateway(), tracker=tracker)
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert delay == 0.0
        assert tracker.active_episode is None


class TestLocalNonPlatformGame:
    def test_local_game_plays_directly_no_gateway_recovery_involved(self):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(is_platform=False)
        app = _app(sm, gateway=gateway)
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert delay == 0.0
        assert gateway.calls == []
        assert sm.sessions["s1"].katrain.plays  # played locally
        assert vision.expected_pushes  # orchestrator absent -> fallback rearm

    def test_stale_cached_white_turn_accepts_live_black_once_with_guard(self):
        session = FakeSession(player_to_move="W")  # cached node 15
        session.katrain.live_player_to_move = "B"  # White E18 is already live node 16
        calls = []

        class GuardedKatrain(FakeKatrain):
            def next_player_to_move(self):
                assert self.ai_ladder_commit_lock._is_owned()
                return super().next_player_to_move()

            def __call__(self, command, coords=None, **kwargs):
                calls.append((command, coords, kwargs))
                super().__call__(command, coords, **kwargs)

        session.katrain.__class__ = GuardedKatrain
        app = _app(FakeSessionManager({"s1": session}))

        delay = asyncio.run(_handle_confirmed_move(app, FakeVision(), "s1", _move(col=5, row=1), log))

        assert delay == 0.0
        assert calls == [("play", (5, 17), {"guard": True, "expected_player": "B"})]
        assert session.katrain.plays == [(5, 17)]

    def test_live_white_turn_rejects_black_despite_cached_black_turn(self):
        session = FakeSession(player_to_move="B")
        session.katrain.live_player_to_move = "W"
        vision = FakeVision()

        delay = asyncio.run(
            _handle_confirmed_move(_app(FakeSessionManager({"s1": session})), vision, "s1", _move(), log)
        )

        assert delay == 0.5
        assert session.katrain.plays == []
        assert vision.expected_pushes

    def test_live_black_ai_turn_still_reaches_final_guard_and_rearms(self):
        from katrain.web.models import EndgameConflict

        session = FakeSession(player_to_move="W")
        session.katrain.live_player_to_move = "B"
        calls = []

        class AiTurnKatrain(FakeKatrain):
            def __call__(self, command, coords=None, **kwargs):
                calls.append((command, coords, kwargs))
                raise EndgameConflict("not_your_turn")

        session.katrain.__class__ = AiTurnKatrain
        vision = FakeVision()

        delay = asyncio.run(
            _handle_confirmed_move(_app(FakeSessionManager({"s1": session})), vision, "s1", _move(), log)
        )

        assert delay == 0.5
        assert calls == [("play", (3, 15), {"guard": True, "expected_player": "B"})]
        assert session.katrain.plays == []
        assert vision.expected_pushes

    @pytest.mark.parametrize("change", ["binding", "game"])
    def test_changed_source_inside_live_turn_lock_cannot_submit(self, change):
        from unittest.mock import MagicMock
        from katrain.vision.config_service import VisionServiceConfig
        from katrain.vision.service import VisionService

        session = FakeSession()
        session.katrain.game = object()
        vision = VisionService(VisionServiceConfig())
        vision._worker = MagicMock()
        vision.bind_session("s1", session=session)
        vision.get_board_observation = lambda: (None, 0)
        entered = []

        class ChangingLock:
            def __enter__(self):
                entered.append(True)
                if change == "binding":
                    vision.bind_session("other", session=FakeSession())
                else:
                    session.katrain.game = object()

            def __exit__(self, *_args):
                return False

        session.katrain.ai_ladder_commit_lock = ChangingLock()
        delay = asyncio.run(
            _handle_confirmed_move(_app(FakeSessionManager({"s1": session})), vision, "s1", _move(), log)
        )

        assert entered
        assert delay == 0.0
        assert session.katrain.plays == []

    def test_central_pvp_precheck_uses_mirror_instead_of_placeholder_turn(self):
        session = FakeSession(player_to_move="W")
        session.game_type = "pvp_lobby"
        session.katrain.live_player_to_move = "B"  # irrelevant local placeholder
        room = SimpleNamespace(my_color="B")
        forwarded = []

        async def forward(*args, **kwargs):
            forwarded.append((args, kwargs))
            return {"state": session.last_state}

        app = _app(FakeSessionManager({"s1": session}))
        app.state.pvp_box_bridge = SimpleNamespace(
            rooms=SimpleNamespace(for_local=lambda *_args: room), forward_move=forward
        )
        app.state.box_sso = SimpleNamespace(active_generation=1)
        vision = FakeVision()
        vision.bound_session_id = "s1"

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert delay == 0.5
        assert forwarded == []
        assert session.katrain.plays == []


class TestCountedReasonsThreshold:
    def test_engine_error_below_threshold_rearms_with_throttle(self):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(outcomes=[PlatformMoveRejectedError("boom", reason="engine_error")])
        tracker = EngineRecoveryTracker(EngineRecoveryConfig(engine_move_max_attempts=3))
        app = _app(sm, gateway=gateway, tracker=tracker)
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert delay == 0.5
        assert tracker.active_episode.count == 1
        assert vision.expected_pushes  # re-armed
        assert sm.broadcasts == []  # no dialog yet

    def test_threshold_stops_rearm_enters_orchestrator_and_broadcasts(self):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(
            outcomes=[
                PlatformMoveRejectedError("e1", reason="engine_error"),
                PlatformMoveRejectedError("e2", reason="engine_error"),
                PlatformMoveRejectedError("e3", reason="engine_error"),
            ]
        )
        tracker = EngineRecoveryTracker(EngineRecoveryConfig(engine_move_max_attempts=3))
        orchestrator = FakeOrchestrator()
        app = _app(sm, gateway=gateway, tracker=tracker, orchestrator=orchestrator)
        vision = FakeVision()

        d1 = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))
        d2 = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))
        d3 = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert (d1, d2) == (0.5, 0.5)
        assert d3 == 0.0  # STOP re-arming at threshold
        pushes_before_trip = len(vision.expected_pushes)
        assert pushes_before_trip == 2  # only the first two re-armed

        assert len(orchestrator.entered) == 1
        coords, token = orchestrator.entered[0]
        assert isinstance(token, str) and token

        assert len(sm.broadcasts) == 1
        sid, payload = sm.broadcasts[0]
        assert sid == "s1"
        assert payload["type"] == "physical_engine_error"
        assert payload["col"] == coords[0] and payload["row"] == coords[1]
        assert payload["attempts"] == 3
        assert payload["detail"] == "e3"
        assert payload["recovery_token"] == token

    def test_position_changed_counts_toward_the_same_episode_as_engine_error(self):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(
            outcomes=[
                PlatformMoveRejectedError("e1", reason="engine_error"),
                PlatformMoveRejectedError("e2", reason="position_changed"),
            ]
        )
        tracker = EngineRecoveryTracker(EngineRecoveryConfig(engine_move_max_attempts=2))
        orchestrator = FakeOrchestrator()
        app = _app(sm, gateway=gateway, tracker=tracker, orchestrator=orchestrator)
        vision = FakeVision()

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))
        d2 = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert d2 == 0.0  # tripped on the 2nd (shared episode, mixed reasons)
        assert len(orchestrator.entered) == 1

    def test_generic_exception_classified_as_engine_error_and_counts(self):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(outcomes=[RuntimeError("tunnel exploded")])
        tracker = EngineRecoveryTracker(EngineRecoveryConfig(engine_move_max_attempts=1))
        orchestrator = FakeOrchestrator()
        app = _app(sm, gateway=gateway, tracker=tracker, orchestrator=orchestrator)
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert delay == 0.0  # threshold=1 -> trips immediately
        assert len(orchestrator.entered) == 1
        assert sm.broadcasts[0][1]["detail"] == "tunnel exploded"


class TestPassthroughReasons:
    @pytest.mark.parametrize("reason", ["pending", "illegal_move", "move_rejected"])
    def test_passthrough_reasons_rearm_and_do_not_count(self, reason):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(outcomes=[PlatformMoveRejectedError("x", reason=reason)])
        tracker = EngineRecoveryTracker(EngineRecoveryConfig(engine_move_max_attempts=3))
        # Seed an existing episode to prove the passthrough reason doesn't touch it.
        tracker.on_failure(game_id="g1", coords=(3, 15), reason="engine_error")
        app = _app(sm, gateway=gateway, tracker=tracker)
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert delay == 0.5
        assert tracker.active_episode.count == 1  # untouched by the passthrough reason


class TestGameEndedReason:
    def test_game_ended_clears_episode_and_does_not_rearm(self):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(outcomes=[PlatformMoveRejectedError("over", reason="game_ended")])
        tracker = EngineRecoveryTracker()
        tracker.on_failure(game_id="g1", coords=(3, 15), reason="engine_error")
        app = _app(sm, gateway=gateway, tracker=tracker)
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert delay == 0.0
        assert tracker.active_episode is None
        assert vision.expected_pushes == []  # no re-arm


class TestSuccessClearsEpisode:
    def test_success_after_failures_clears_the_episode(self):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(outcomes=[PlatformMoveRejectedError("e1", reason="engine_error"), "ok"])
        tracker = EngineRecoveryTracker()
        app = _app(sm, gateway=gateway, tracker=tracker, orchestrator=None)
        vision = FakeVision()

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))
        assert tracker.active_episode.count == 1

        d2 = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))
        assert d2 == 0.0
        assert tracker.active_episode is None


class TestNoTrackerConfigured:
    def test_missing_tracker_falls_back_to_legacy_always_rearm(self):
        sm = FakeSessionManager({"s1": FakeSession()})
        gateway = FakeGateway(outcomes=[PlatformMoveRejectedError("boom", reason="engine_error")])
        app = _app(sm, gateway=gateway)  # no engine_recovery attribute at all
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

        assert delay == 0.5
        assert vision.expected_pushes


class TestEngineGameWhoseContextIsGone:
    def test_a_move_after_the_engine_game_ended_goes_to_the_gateway_not_the_local_tree(self):
        session = FakeSession(player_to_move="B")
        session.katrain.platform_engine_color = "W"
        gateway = FakeGateway(is_platform=False, outcomes=[PlatformMoveRejectedError("over", reason="game_ended")])
        vision = FakeVision()
        app = _app(FakeSessionManager({"s1": session}), gateway=gateway, tracker=EngineRecoveryTracker())

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(color=BLACK), log))

        assert gateway.calls == [("s1", 3, 15)]
        assert session.katrain.plays == []
        assert vision.expected_pushes == []
        assert delay == 0.0


class TestGameEndedIsRecordedOffRequest:
    def test_game_ended_is_recorded_off_request(self, monkeypatch):
        from unittest.mock import AsyncMock

        import katrain.web.server as server

        session = FakeSession()
        gateway = FakeGateway(outcomes=[PlatformMoveRejectedError("over", reason="game_ended")])
        app = _app(FakeSessionManager({"s1": session}), gateway=gateway, tracker=EngineRecoveryTracker())
        recorder = AsyncMock()
        monkeypatch.setattr(server, "_record_platform_engine_game_off_request", recorder)

        delay = asyncio.run(_handle_confirmed_move(app, FakeVision(), "s1", _move(), log))

        assert delay == 0.0
        recorder.assert_awaited_once_with(session, app)

    def test_other_rejections_record_nothing(self, monkeypatch):
        from unittest.mock import AsyncMock

        import katrain.web.server as server

        gateway = FakeGateway(outcomes=[PlatformMoveRejectedError("boom", reason="engine_error")])
        app = _app(FakeSessionManager({"s1": FakeSession()}), gateway=gateway, tracker=EngineRecoveryTracker())
        recorder = AsyncMock()
        monkeypatch.setattr(server, "_record_platform_engine_game_off_request", recorder)

        asyncio.run(_handle_confirmed_move(app, FakeVision(), "s1", _move(), log))

        recorder.assert_not_awaited()


def _board_with(cells):
    """19x19 vision board (row-major, 0=empty/1=black/2=white) with `cells` set."""
    board = [[0] * 19 for _ in range(19)]
    for (row, col), color in cells.items():
        board[row][col] = color
    return board


def _confirmed(col=3, row=3, color=BLACK, seq=0):
    return ConfirmedMove(col=col, row=row, color=color, observation_seq=seq)


# vision (row=3, col=3) -> katrain coords (col=3, 19-1-3=15). The gateway is called with
# katrain coords, so every "it was submitted" assertion below uses 15, not 3.
SUBMITTED = ("s1", 3, 15)


class TestSubmitTimePresenceRecheck:
    """L0a: confirm -> submit has a real gap (0.45s median, 3.02s measured worst case on
    RK3562 2026-09-20). A stone that vanished during that gap must not be committed.

    Two conditions must BOTH hold to cancel: the board reading is from an observation
    strictly newer than the one that confirmed the move, and the cell is empty in it.
    Anything else — no board, an observation no newer than the confirmation, an
    unreadable board — is "unknown", and unknown always submits. Dropping a real move
    is a worse failure than letting a rare phantom past the other three defences."""

    def test_move_dropped_when_a_newer_observation_shows_the_cell_empty(self):
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="B")})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()
        vision.detected_board = _board_with({})
        vision.observation_seq = 12  # strictly newer than the confirmation below

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _confirmed(seq=11), log))

        assert delay == 0.5
        assert gateway.calls == []  # never reached the tunnel
        assert vision.expected_pushes  # re-armed so a real stone gets another chance

    def test_stale_observation_never_cancels(self):
        """THE regression this gate exists for: worker.py publishes status at 1 Hz, so
        the newest published board can predate the stone entirely. An observation that
        is not newer than the confirmation proves nothing."""
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="B")})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()
        vision.detected_board = _board_with({})  # empty, but from BEFORE the stone landed
        vision.observation_seq = 11

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _confirmed(seq=11), log))

        assert gateway.calls == [SUBMITTED]

    def test_move_submitted_when_the_stone_is_still_present(self):
        """Deliberately asymmetric cell (row=3, col=15, not the row==col default the other
        tests in this class use): board[move_data.row][move_data.col] is populated, and
        board[move_data.col][move_data.row] is left empty, so a row/col transposition
        anywhere in the still_present indexing turns this red instead of staying green."""
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="B")})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()
        vision.detected_board = _board_with({(3, 15): BLACK})
        vision.observation_seq = 12

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _confirmed(col=15, row=3, seq=11), log))

        # vision (row=3, col=15) -> katrain coords (col=15, 19-1-3=15).
        assert gateway.calls == [("s1", 15, 15)]

    def test_move_submitted_when_there_is_no_observation(self):
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="B")})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()
        vision.detected_board = None
        vision.observation_seq = 99

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _confirmed(seq=11), log))

        assert gateway.calls == [SUBMITTED]

    def test_wrong_colour_at_the_cell_is_not_a_disappearance(self):
        """Only EMPTY cancels. A stone of the other colour is a colour misread, which the
        turn guard and the colour invariant handle — not a vanished stone."""
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="B")})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()
        vision.detected_board = _board_with({(3, 3): WHITE})
        vision.observation_seq = 12

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _confirmed(seq=11), log))

        assert gateway.calls == [SUBMITTED]

    def test_unstamped_move_always_submits_even_if_the_cell_reads_empty(self):
        """seq 0 means "never stamped" (both workers bump their counter to >=1 in the same
        loop iteration, strictly before a confirmation can be stamped — see worker.py:362/483
        and worker_inprocess.py:417/531). Without a stamp there is no reference point, so
        comparing observed_seq against 0 would make ANY observation count as "newer" and
        collapse this into the naive "is the cell empty now?" check the design rejects."""
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="B")})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()
        vision.detected_board = _board_with({})  # empty at the confirmed cell
        vision.observation_seq = 1  # > 0, would look "newer" than an unstamped move's seq

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _confirmed(seq=0), log))

        assert gateway.calls == [SUBMITTED]
        assert delay == 0.0

    def test_observation_read_failure_submits_anyway_and_logs_the_disabled_guard(self, caplog):
        """Fail-open (never let a status read block a real move) is deliberate and must
        stay. But a guard that silently disables itself is indistinguishable from a
        healthy one from the outside — exactly the failure shape this whole plan exists
        to fix. The raise must come from the real collaborator (get_board_observation),
        not from patching the logger, and the move must still go through."""
        sm = FakeSessionManager({"s1": FakeSession(player_to_move="B")})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()
        vision.raise_on_get_board_observation = RuntimeError("camera worker crashed")

        with caplog.at_level(logging.WARNING, logger="test_vision_move_poller"):
            asyncio.run(_handle_confirmed_move(app, vision, "s1", _confirmed(seq=11), log))

        assert gateway.calls == [SUBMITTED]  # fail-open: still submitted, unchecked
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "L0a" in warnings[0].getMessage()
        assert "disabled" in warnings[0].getMessage()
        assert warnings[0].exc_info is not None  # the RuntimeError is attached, not swallowed


class TestPlatformTurnGuard:
    """L0b: the turn check at the top of _handle_confirmed_move reads
    session.last_state, which the code's own comment calls a possibly-stale
    broadcast frame. The local branch re-checks inside the commit lock via
    guard=True/expected_player; the cross-platform branch had no equivalent, so a
    move could reach the remote tunnel on a turn that had already passed."""

    def test_stale_broadcast_does_not_let_a_late_move_reach_the_tunnel(self):
        session = FakeSession(player_to_move="B")  # broadcast frame still says B
        session.katrain.live_player_to_move = "W"  # but the live game has moved on
        sm = FakeSessionManager({"s1": session})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()

        delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(color=BLACK), log))

        assert delay == 0.5
        assert gateway.calls == []
        assert vision.expected_pushes  # re-armed

    def test_live_turn_agreeing_still_submits(self):
        session = FakeSession(player_to_move="B")
        session.katrain.live_player_to_move = "B"
        sm = FakeSessionManager({"s1": session})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(col=3, row=3, color=BLACK), log))

        assert gateway.calls == [SUBMITTED]  # katrain coords: row 3 flips to 19-1-3=15

    def test_unavailable_live_turn_does_not_block(self):
        """No game yet / accessor missing -> None -> fall back to the existing behaviour
        rather than refusing every move."""
        session = FakeSession(player_to_move="B")
        session.katrain.live_player_to_move = None
        sm = FakeSessionManager({"s1": session})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()

        asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(col=3, row=3, color=BLACK), log))

        assert gateway.calls == [SUBMITTED]  # katrain coords: row 3 flips to 19-1-3=15

    def test_live_turn_read_failure_submits_anyway_and_logs_the_disabled_guard(self, caplog):
        """Same fail-open contract as L0a's read, same reason to log it: a guard that
        silently disables itself is indistinguishable from a healthy one from the
        outside. The raise must come from the real collaborator (next_player_to_move),
        not from patching the logger, and the move must still go through."""
        session = FakeSession(player_to_move="B")
        session.katrain.raise_on_next_player_to_move = RuntimeError("game tree corrupted")
        sm = FakeSessionManager({"s1": session})
        gateway = FakeGateway()
        app = _app(sm, gateway=gateway)
        vision = FakeVision()

        with caplog.at_level(logging.WARNING, logger="test_vision_move_poller"):
            asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(col=3, row=3, color=BLACK), log))

        assert gateway.calls == [SUBMITTED]  # fail-open: still submitted, unchecked
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "L0b" in warnings[0].getMessage()
        assert "disabled" in warnings[0].getMessage()
        assert warnings[0].exc_info is not None  # the RuntimeError is attached, not swallowed


class TestLiveTurnAccessor:
    """The real `WebKaTrain.next_player_to_move` — the collaborator every test above
    fakes on `FakeKatrain`. Nothing exercised the implementation itself, so an inverted
    reading would keep the whole class green while L0b refused every legitimate
    cross-platform vision move for the rest of the game: F2 at full scale, produced by
    the guard built to prevent F1."""

    def _katrain(self, node):
        from katrain.web.interface import WebKaTrain

        # __init__ builds engines, config and a Kivy-free UI bridge; this method reads
        # exactly two attributes, so construct the object without running any of that.
        katrain = WebKaTrain.__new__(WebKaTrain)
        katrain.game = None if node is None else SimpleNamespace(current_node=node)
        return katrain

    def test_reports_the_colour_the_live_game_expects_next(self):
        """`next_player`, NOT `player`: `player` is the colour of the move ALREADY at this
        node, which is the opposite of whose turn it is.

        Mutation-proven: `node.next_player` -> `node.player` returns "B" here.
        """
        katrain = self._katrain(SimpleNamespace(next_player="W", player="B"))

        assert katrain.next_player_to_move() == "W"

    def test_no_game_yet_reads_as_unknown(self):
        """None is the fail-open value L0b falls back on (test_unavailable_live_turn_does
        _not_block) — a session with no game must never refuse moves."""
        assert self._katrain(None).next_player_to_move() is None

    def test_a_game_without_a_current_node_reads_as_unknown(self):
        katrain = self._katrain(SimpleNamespace(next_player="W", player="B"))
        katrain.game = SimpleNamespace(current_node=None)

        assert katrain.next_player_to_move() is None


def test_bound_move_finally_releases_on_early_return_and_preserves_new_binding_after_await():
    from unittest.mock import MagicMock
    from katrain.vision.service import VisionService
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import CommandType

    async def run():
        a, b = FakeSession(), FakeSession()
        manager = FakeSessionManager({"a": a, "b": b})
        vision = VisionService(VisionServiceConfig())
        vision._worker = MagicMock()
        vision.get_board_observation = lambda: (None, 0)
        vision.bind_session("a", session=a)
        source = vision.capture_binding_source("a", a)
        vision.publish_expected_from_stones(source, [], expected_node_id=5150)
        entered, complete = asyncio.Event(), asyncio.Event()

        class Gateway(FakeGateway):
            async def play_move(self, *args, **kwargs):
                entered.set()
                await complete.wait()
                raise PlatformMoveRejectedError("late A", reason="engine_error")

        tracker = EngineRecoveryTracker()
        app = _app(manager, Gateway(), tracker)
        move = ConfirmedMove(3, 3, 1, 9, vision.binding_epoch, vision.expected_revision)
        task = asyncio.create_task(_handle_confirmed_move(app, vision, "a", move, log))
        await entered.wait()
        vision.bind_session("b", session=b)
        source_b = vision.capture_binding_source("b", b)
        vision.publish_expected_from_stones(source_b, [], expected_node_id=5150)
        before = vision._worker.send_command.call_count
        revision = vision.expected_revision
        complete.set()
        await task
        assert tracker.active_episode is None
        assert vision.expected_revision == revision
        assert vision._worker.send_command.call_count == before
        # An early local-window guard still releases this call's exact token.
        b.katrain.game_type = "pvp_local"
        own = ConfirmedMove(4, 4, 1, 10, vision.binding_epoch, revision)
        await _handle_confirmed_move(app, vision, "b", own, log)
        cmd = vision._worker.send_command.call_args.args[0]
        assert cmd.action == CommandType.RELEASE_CONFIRMED_MOVE
        assert cmd.data == {"token": own.token}

    asyncio.run(run())


@pytest.mark.parametrize(
    "exit_path", ["missing", "local_window", "wrong_turn", "vanished", "ranked_guard", "exception", "cancel"]
)
def test_every_handler_exit_releases_its_exact_token(exit_path):
    from unittest.mock import MagicMock
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import CommandType
    from katrain.vision.service import VisionService

    async def run():
        session = FakeSession()
        manager = FakeSessionManager({"s1": session})
        vision = VisionService(VisionServiceConfig())
        vision._worker = MagicMock()
        vision.bind_session("s1", session=session)
        source = vision.capture_binding_source("s1", session)
        vision.publish_expected_from_stones(source, [], expected_node_id=5150)
        vision.get_board_observation = lambda: (None, 0)
        move = ConfirmedMove(3, 3, 1, 8, vision.binding_epoch, vision.expected_revision)
        entered, waiting = asyncio.Event(), asyncio.Event()

        class Gateway(FakeGateway):
            async def play_move(self, *args, **kwargs):
                entered.set()
                await waiting.wait()

        app = _app(manager, gateway=Gateway() if exit_path == "cancel" else None)
        if exit_path == "missing":
            manager.sessions.clear()
        elif exit_path == "local_window":
            session.katrain.game_type = "pvp_local"
        elif exit_path == "ranked_guard":
            session.game_type = "ai_ladder_ranked"  # actual guard rejects absent trusted binding
            session.session_id = "s1"
        elif exit_path == "wrong_turn":
            session.last_state["player_to_move"] = "W"
            session.katrain.live_player_to_move = "W"
        elif exit_path == "vanished":
            vision.get_board_observation = lambda: ([[0] * 19 for _ in range(19)], 9)
        elif exit_path == "exception":

            class Broken(FakeKatrain):
                def __call__(self, *args, **kwargs):
                    raise RuntimeError("commit failed")

            session.katrain.__class__ = Broken
        if exit_path == "cancel":
            task = asyncio.create_task(_handle_confirmed_move(app, vision, "s1", move, log))
            await entered.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif exit_path == "exception":
            with pytest.raises(RuntimeError):
                await _handle_confirmed_move(app, vision, "s1", move, log)
        else:
            await _handle_confirmed_move(app, vision, "s1", move, log)
        command = vision._worker.send_command.call_args.args[0]
        assert command.action == CommandType.RELEASE_CONFIRMED_MOVE
        assert command.data == {"token": move.token}

    asyncio.run(run())


@pytest.mark.parametrize("rebind", [False, True])
def test_central_bridge_uses_merged_mirror_and_cannot_mutate_rebound_physical_state(rebind):
    from tests.platforms.test_gateway import bound_vision_gateway
    from katrain.vision.ipc import CommandType
    from katrain.web.core.pvp_box_bridge import PvpBoxBridge, PvpBoxRemoteError

    async def run():
        app, a, vision, orch, pm, adapter, ctx = bound_vision_gateway()
        a.game_type = "pvp_lobby"
        a.last_state = {**a.last_state, "game_id": "remote-a", "current_node_index": 0}
        vision.bind_session("s", session=a)
        orch.on_bind("s", a)
        entered, returned = asyncio.Event(), asyncio.Event()
        room = SimpleNamespace(my_color="B")
        sessions = {"s": a}
        app.state.session_manager.get_session = lambda sid: sessions[sid]

        async def forward(*args, **kwargs):
            entered.set()
            await returned.wait()
            if rebind:
                raise PvpBoxRemoteError("late outage for A")
            return {
                "state": {
                    **a.last_state,
                    "stones": [["B", [3, 15], None, 1]],
                    "current_node_id": 99,
                    "current_node_index": 1,
                }
            }

        app.state.pvp_box_bridge = SimpleNamespace(
            forward_move=forward,
            newer_state=PvpBoxBridge.newer_state,
            rooms=SimpleNamespace(for_local=lambda *_: room),
        )
        app.state.box_sso = SimpleNamespace(active_generation=1)
        move = ConfirmedMove(3, 3, 1, 9, vision.binding_epoch, vision.expected_revision)
        task = asyncio.create_task(_handle_confirmed_move(app, vision, "s", move, log))
        await entered.wait()
        if rebind:
            b = FakeSession()
            b.katrain.update_state_callback = None
            sessions["b"] = b
            vision.bind_session("b", session=b)
            orch.on_bind("b", b)
            before = vision._worker.send_command.call_count
            revision = vision.expected_revision
        returned.set()
        await task
        if rebind:
            assert vision.expected_revision == revision
            assert vision._worker.send_command.call_count == before
            assert not orch._pause_reasons
            assert orch._session is b
        else:
            assert a.katrain.game.current_node.depth == 0  # the local game is only a placeholder
            assert a.last_state["current_node_id"] == 99
            commands = [call.args[0] for call in vision._worker.send_command.call_args_list]
            assert commands[-2].action == CommandType.SET_EXPECTED_BOARD
            assert commands[-2].data["board"][3][3] == 1
            assert commands[-1].action == CommandType.RELEASE_CONFIRMED_MOVE
        await orch.shutdown()

    asyncio.run(run())


def test_old_confirmation_cannot_enter_replacement_game_without_new_binding():
    from katrain.core.game import BaseGame
    from tests.platforms.test_gateway import bound_vision_gateway

    async def run():
        app, session, vision, orch, pm, adapter, ctx = bound_vision_gateway()
        move = ConfirmedMove(3, 3, 1, 9, vision.binding_epoch, vision.expected_revision)
        session.katrain.game = BaseGame(
            session.katrain, game_properties={"SZ": 19, "RU": "japanese"}, bypass_config=True
        )
        await _handle_confirmed_move(app, vision, "s", move, log)
        assert session.katrain.game.current_node.depth == 0
        assert adapter.sent == []
        await orch.shutdown()

    asyncio.run(run())


def test_game_replacement_while_waiting_for_commit_lock_cannot_receive_old_move():
    from katrain.core.game import BaseGame
    from katrain.web.server import _vision_game_replacement
    from tests.platforms.test_gateway import bound_vision_gateway

    async def run():
        app, session, vision, orch, pm, adapter, ctx = bound_vision_gateway()
        app.state.vision = vision
        app.state.platform_gateway = None  # actual local submit branch
        locked, presence_read = threading.Event(), threading.Event()
        move = ConfirmedMove(3, 3, 1, 9, vision.binding_epoch, vision.expected_revision)

        def replace():
            with session.lock, _vision_game_replacement(app, session):
                locked.set()
                assert presence_read.wait(2)
                session.katrain.game = BaseGame(
                    session.katrain, game_properties={"SZ": 19, "RU": "japanese"}, bypass_config=True
                )
                session.last_state = session.katrain.get_state()

        def observation():
            presence_read.set()  # handler captured G1 and is about to acquire session.lock
            return None, 0

        vision.get_board_observation = observation
        thread = threading.Thread(target=replace)
        thread.start()
        assert locked.wait(2)
        await _handle_confirmed_move(app, vision, "s", move, log)
        thread.join()
        assert session.katrain.game.current_node.depth == 0
        assert vision.bound_session_id is None
        await orch.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("interleave", ["none", "ai", "source", "parent"])
def test_local_reference_receipt_uses_actual_commit_before_later_publish_and_release(interleave):
    from unittest.mock import MagicMock
    from katrain.core.constants import PLAYER_HUMAN
    from katrain.core.sgf_parser import Move
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import CommandType
    from katrain.vision.service import VisionService
    from katrain.web.interface import WebKaTrain

    w = WebKaTrain(force_package_config=True, enable_engine=False)
    w.save_config = lambda *args, **kwargs: None
    w.message_callback = lambda *args, **kwargs: None
    w.start()
    for player in w.players_info.values():
        player.update(player_type=PLAYER_HUMAN)
    session = FakeSession()
    session.katrain = w
    manager = FakeSessionManager({"s1": session})
    app = _app(manager)
    vision = VisionService(VisionServiceConfig())
    vision._worker = MagicMock()
    vision.bind_session("s1", session=session)
    source = vision.capture_binding_source("s1", session)
    parent = w.game.current_node
    vision.publish_expected_from_stones(source, [], expected_node_id=id(parent))
    vision.get_board_observation = lambda: (None, 0)
    move = ConfirmedMove(3, 3, 1, 8, vision.binding_epoch, vision.expected_revision)
    if interleave == "parent":
        # Authority changed twice without a state broadcast; live turn alone is insufficient.
        w.game.play(Move((10, 10), player="B"))
        w.game.play(Move((11, 11), player="W"))
    published = []

    def callback(*_):
        if published:
            return
        published.append(True)
        if interleave == "ai":
            w.game.play(Move((4, 14), player="W"))
            vision.publish_expected_from_stones(
                source, w.get_state()["stones"], expected_node_id=id(w.game.current_node)
            )
        elif interleave == "source":
            vision.bind_session("replacement", session=FakeSession())

    w.update_state_callback = callback
    vision._worker.send_command.reset_mock()
    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", move, log))
    assert delay == 0.0
    commands = [c.args[0] for c in vision._worker.send_command.call_args_list]
    accepts = [c for c in commands if c.action == CommandType.ACCEPT_REFERENCE_CANDIDATE]
    if interleave == "parent":
        assert accepts == []
        return
    assert len(accepts) == 1
    receipt = accepts[0]
    index = commands.index(receipt)
    assert commands[index - 1].action == CommandType.SET_EXPECTED_BOARD
    assert receipt.data["accepted_parent_node_id"] == id(parent)
    assert receipt.data["accepted_board"][3][3] == 1
    assert receipt.data["accepted_board"][4][4] == 0
    assert receipt.data["accepted_target"].expected_node_id == commands[index - 1].data["expected_node_id"]
    if interleave != "source":
        assert commands[-1].action == CommandType.RELEASE_CONFIRMED_MOVE
    if interleave == "ai":
        assert commands[-2].data["expected_node_id"] == id(w.game.current_node)
        assert commands[-2].data["board"][4][4] == 2


@pytest.mark.parametrize("outcome", ["accepted", "late_after_ai", "rejected"])
def test_real_local_game_commit_hands_qualified_photo_to_real_worker(outcome):
    """Exercise game→service FIFO→worker adoption with only hardware/model fakes."""
    import numpy as np
    from katrain.core.constants import PLAYER_HUMAN
    from katrain.core.sgf_parser import Move
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import CommandType
    from katrain.vision.service import VisionService
    from katrain.web.interface import WebKaTrain
    from katrain.web.api.v1.endpoints.vision import reference_candidate_enabled_for_session
    from tests.test_vision.test_reference_frame import _lifecycle_worker, _source, _board_frame, _det

    w = WebKaTrain(force_package_config=True, enable_engine=False)
    w.save_config = lambda *args, **kwargs: None
    w.message_callback = lambda *args, **kwargs: None
    w.start()
    for player in w.players_info.values():
        player.update(player_type=PLAYER_HUMAN)
    session = FakeSession()
    session.katrain = w
    app = _app(FakeSessionManager({"s1": session}))
    worker, _, _ = _lifecycle_worker()
    vision = VisionService(VisionServiceConfig())
    vision._worker = worker
    vision.bind_session(
        "s1",
        session=session,
        reference_candidate_enabled=reference_candidate_enabled_for_session(app, "s1", session),
    )
    source = vision.capture_binding_source("s1", session)
    parent = w.game.current_node
    vision.publish_expected_from_stones(source, [], expected_node_id=id(parent))
    worker._drain_commands()
    baseline = worker._reference_target
    accepted = np.zeros((19, 19), dtype=int)
    accepted[3, 3] = 1
    image = _board_frame([(3, 3, 1)])
    worker._detector.detect.return_value = [_det(3, 3, 0)]
    _source(worker, 1, raw=image)
    gray = _source(worker, 2, raw=image)
    move = ConfirmedMove(3, 3, 1, 8, vision.binding_epoch, vision.expected_revision)
    worker._stage_reference_candidate(move, accepted, accepted, gray)
    frozen = worker._reference_candidate
    assert frozen is not None and frozen.baseline == baseline
    vision.get_board_observation = lambda: (None, 0)
    if outcome == "rejected":
        w.game.play(Move((10, 10), player="B"))
        w.game.play(Move((11, 11), player="W"))
    elif outcome == "late_after_ai":

        def ai_callback(*_):
            if w.game.current_node.depth != 1:
                return
            w.game.play(Move((4, 14), player="W"))
            vision.publish_expected_from_stones(
                source, w.get_state()["stones"], expected_node_id=id(w.game.current_node)
            )

        w.update_state_callback = ai_callback
    asyncio.run(_handle_confirmed_move(app, vision, "s1", move, log))
    queued = []
    while not worker._cmd_queue.empty():
        queued.append(worker._cmd_queue.get_nowait())
    if outcome == "late_after_ai":
        receipts = [cmd for cmd in queued if cmd.action == CommandType.ACCEPT_REFERENCE_CANDIDATE]
        queued = [
            cmd
            for cmd in queued
            if cmd.action not in (CommandType.ACCEPT_REFERENCE_CANDIDATE, CommandType.RELEASE_CONFIRMED_MOVE)
        ] + receipts
    for cmd in queued:
        worker.send_command(cmd)
    before_inferences = worker._detector.detect.call_count
    worker._drain_commands()
    if outcome == "accepted":
        assert worker._reference is frozen.reference
        assert worker._reference_position == worker._reference_target
        assert worker._reference.board[3, 3] == 1
    else:
        assert worker._reference is None
    assert worker._detector.detect.call_count == before_inferences


@pytest.mark.parametrize("mode", ["unusable", "no_board", "wrong_color", "missing_unrelated", "not_caught_up"])
def test_poller_fails_closed_when_observation_unusable_or_wrong_color_or_parent_invalid_on_platform_game(mode):
    from katrain.core.game import BaseGame
    from katrain.core.sgf_parser import Move
    from katrain.vision.ipc import WorkerStatus
    from katrain.vision.service import VisionService
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.web.platforms.gateway import PlatformCommandGateway
    from katrain.web.platforms.manager import PlatformManager
    from katrain.web.platforms.models import PlatformGameContext

    class RealKatrain:
        def __init__(self):
            self.ai_ladder_commit_lock = threading.RLock()
            self.update_state_callback = None
            self.game = BaseGame(self, game_properties={"SZ": 19, "RU": "japanese"}, bypass_config=True)
            # Pre-play B(10,10) and W(11,11) so it is Black's turn and parent has stones.
            self.game.play(Move((10, 10), player="B"))
            self.game.play(Move((11, 11), player="W"))

        def config(self, *_):
            return None

        def get_state(self):
            return {
                "game_id": self.game.game_id,
                "current_node_id": id(self.game.current_node),
                "board_size": [19, 19],
                "player_to_move": self.game.current_node.next_player,
                "end_result": self.game.end_result,
                "stones": [[m.player, list(m.coords), None, i + 1] for i, m in enumerate(self.game.stones)],
            }

        def next_player_to_move(self):
            return self.game.current_node.next_player

        @property
        def next_player_info(self):
            return SimpleNamespace(player=self.game.current_node.next_player)

    session = FakeSession(player_to_move="B")
    session.katrain = RealKatrain()
    session.last_state = session.katrain.get_state()
    sm = FakeSessionManager({"s1": session})
    pm = PlatformManager(sm)
    adapter = SimpleNamespace(submit_engine_move=lambda *_: None, rebuild_engine_moves=lambda *_: None)
    pm._adapters["golaxy"] = adapter
    ctx = PlatformGameContext(session_id="s1", platform="golaxy", remote_game_id="g1", my_color="B", is_engine=True)
    pm._active_games["g1"] = ctx
    pm._session_to_game["s1"] = "g1"

    gateway = PlatformCommandGateway(pm, sm)
    gateway_calls = []

    async def spy_play_move(sid, col, row, user_id=0, **kwargs):
        gateway_calls.append((sid, col, row, kwargs))
        return {"status": "ok"}

    gateway.play_move = spy_play_move

    board = _board_with({(18 - 10, 10): BLACK, (18 - 11, 11): WHITE, (3, 3): BLACK})
    frame_usable = True
    if mode == "unusable":
        frame_usable = False
    elif mode == "no_board":
        board = None
    elif mode == "wrong_color":
        board[3][3] = WHITE
    elif mode == "missing_unrelated":
        board[18 - 10][10] = 0

    status = WorkerStatus(
        detected_board=board,
        observation_seq=10,
        camera_stream_generation=1,
        camera_frame_seq=20,
        camera_frame_ts=123.0,
        frame_usable=frame_usable,
        expected_node_id=id(session.katrain.game.current_node),
    )

    class DetailsWorker:
        def send_command(self, _cmd):
            pass

        def get_status(self):
            return status

        def poll_events(self):
            return []

    vision = VisionService(VisionServiceConfig())
    vision._worker = DetailsWorker()
    vision.bind_session("s1", session=session)
    orch = SimpleNamespace(board_caught_up=(mode != "not_caught_up"))
    app = _app(sm, gateway=gateway, orchestrator=orch)
    move = ConfirmedMove(
        col=3,
        row=3,
        color=BLACK,
        observation_seq=9,
        binding_epoch=vision.binding_epoch,
        expected_revision=vision.expected_revision,
        expected_node_id=id(session.katrain.game.current_node),
    )

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", move, log))

    assert delay == 0.5
    assert gateway_calls == []


@pytest.mark.parametrize("reason", ["uncertain_submission", "needs_resync"])
def test_poller_does_not_rearm_when_gateway_rejects_with_uncertain_or_needs_resync(reason):
    sm = FakeSessionManager({"s1": FakeSession()})
    gateway = FakeGateway(outcomes=[PlatformMoveRejectedError("uncertain", reason=reason)])
    app = _app(sm, gateway=gateway)
    vision = FakeVision()

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _move(), log))

    assert delay == 0.5
    assert vision.expected_pushes == []


def test_unstamped_confirmed_move_passes_when_expected_revision_advanced():
    from unittest.mock import MagicMock
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.service import VisionService

    session = FakeSession(player_to_move="B")
    sm = FakeSessionManager({"s1": session})
    app = _app(sm)
    vision = VisionService(VisionServiceConfig())
    vision._worker = MagicMock()
    vision.bind_session("s1", session=session)
    source = vision.capture_binding_source("s1", session)
    vision.publish_expected_from_stones(source, [], expected_node_id=5150)
    assert vision.expected_revision >= 1
    vision.get_board_observation = lambda: (None, 0)

    unstamped = ConfirmedMove(col=3, row=3, color=BLACK, observation_seq=1, binding_epoch=0, expected_revision=0)
    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", unstamped, log))

    assert delay == 0.0
    assert session.katrain.plays == [(3, 15)]


def _make_real_local_session(
    *, game_type="free", black_human=True, white_human=False, player_b_id=None, player_w_id=None
):
    from katrain.core.constants import PLAYER_AI, PLAYER_HUMAN
    from katrain.core.game import BaseGame
    from katrain.core.sgf_parser import Move

    class RealLocalKatrain:
        def __init__(self):
            self.ai_ladder_commit_lock = threading.RLock()
            self.update_state_callback = None
            self.game_type = game_type
            self.plays = []
            self.players_info = {
                "B": SimpleNamespace(
                    human=black_human,
                    ai=not black_human,
                    player_type=PLAYER_HUMAN if black_human else PLAYER_AI,
                ),
                "W": SimpleNamespace(
                    human=white_human,
                    ai=not white_human,
                    player_type=PLAYER_HUMAN if white_human else PLAYER_AI,
                ),
            }
            self.game = BaseGame(self, game_properties={"SZ": 19, "RU": "japanese"}, bypass_config=True)
            self.game.play(Move((10, 10), player="B"))
            self.game.play(Move((11, 11), player="W"))

        def config(self, *_):
            return None

        def get_state(self):
            return {
                "game_id": self.game.game_id,
                "current_node_id": id(self.game.current_node),
                "board_size": [19, 19],
                "player_to_move": self.game.current_node.next_player,
                "end_result": self.game.end_result,
                "stones": [[m.player, list(m.coords), None, i + 1] for i, m in enumerate(self.game.stones)],
            }

        def next_player_to_move(self):
            return self.game.current_node.next_player

        @property
        def next_player_info(self):
            return SimpleNamespace(player=self.game.current_node.next_player)

        def __call__(self, command, coords=None, **kwargs):
            if command == "play":
                self.plays.append(coords)
                self.game.play(Move(coords=coords, player=self.game.current_node.next_player))

    kt = RealLocalKatrain()
    return SimpleNamespace(
        session_id="s1",
        game_type=game_type,
        mode="play",
        player_b_id=player_b_id,
        player_w_id=player_w_id,
        katrain=kt,
        last_state=kt.get_state(),
        lock=threading.RLock(),
    )


@pytest.mark.parametrize("mode", ["unusable", "no_board", "wrong_color", "missing_unrelated", "not_caught_up"])
def test_free_ai_mode_with_real_vision_service_fails_closed(mode):
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import WorkerStatus
    from katrain.vision.service import VisionService

    session = _make_real_local_session(game_type="free", black_human=True, white_human=False)
    sm = FakeSessionManager({"s1": session})
    board = _board_with({(18 - 10, 10): BLACK, (18 - 11, 11): WHITE, (3, 3): BLACK})
    frame_usable = True
    if mode == "unusable":
        frame_usable = False
    elif mode == "no_board":
        board = None
    elif mode == "wrong_color":
        board[3][3] = WHITE
    elif mode == "missing_unrelated":
        board[18 - 10][10] = 0

    status = WorkerStatus(
        detected_board=board,
        observation_seq=10,
        frame_usable=frame_usable,
        expected_node_id=id(session.katrain.game.current_node),
    )

    class DetailsWorker:
        def send_command(self, _cmd):
            pass

        def get_status(self):
            return status

        def poll_events(self):
            return []

    vision = VisionService(VisionServiceConfig())
    vision._worker = DetailsWorker()
    vision.bind_session("s1", session=session)
    orch = SimpleNamespace(board_caught_up=(mode != "not_caught_up"))
    app = _app(sm, orchestrator=orch)
    move = ConfirmedMove(
        col=3,
        row=3,
        color=BLACK,
        observation_seq=9,
        binding_epoch=vision.binding_epoch,
        expected_revision=vision.expected_revision,
        expected_node_id=id(session.katrain.game.current_node),
    )

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", move, log))

    assert delay == 0.5
    assert session.katrain.plays == []


@pytest.mark.parametrize(
    ("game_type", "white_human", "player_w_id", "expect_allowed"),
    [
        ("free", False, None, False),
        ("free", True, None, True),
        ("pvp_online", True, 2, False),
    ],
)
def test_free_mode_opposite_extra_allowed_only_for_two_human_local(game_type, white_human, player_w_id, expect_allowed):
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import WorkerStatus
    from katrain.vision.service import VisionService

    session = _make_real_local_session(
        game_type=game_type, black_human=True, white_human=white_human, player_w_id=player_w_id
    )
    sm = FakeSessionManager({"s1": session})
    # Observed board has Black (3,3) plus a legal follow-up White (4,4) already placed on the board.
    board = _board_with({(18 - 10, 10): BLACK, (18 - 11, 11): WHITE, (3, 3): BLACK, (4, 4): WHITE})
    status = WorkerStatus(
        detected_board=board,
        observation_seq=10,
        frame_usable=True,
        expected_node_id=id(session.katrain.game.current_node),
    )

    class DetailsWorker:
        def send_command(self, _cmd):
            pass

        def get_status(self):
            return status

        def poll_events(self):
            return []

    vision = VisionService(VisionServiceConfig())
    vision._worker = DetailsWorker()
    vision.bind_session("s1", session=session)
    app = _app(sm)
    move = ConfirmedMove(
        col=3,
        row=3,
        color=BLACK,
        observation_seq=9,
        binding_epoch=vision.binding_epoch,
        expected_revision=vision.expected_revision,
        expected_node_id=id(session.katrain.game.current_node),
    )

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", move, log))

    if expect_allowed:
        assert delay == 0.0
        assert session.katrain.plays == [(3, 15)]
    else:
        assert delay == 0.5
        assert session.katrain.plays == []


def test_free_ai_reach_across_transient_unusable_does_not_submit_phantom_g11():
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import WorkerStatus
    from katrain.vision.service import VisionService

    session = _make_real_local_session(game_type="free", black_human=True, white_human=False)
    sm = FakeSessionManager({"s1": session})
    # Phantom G11 (row=8, col=6) confirmed while hand motion then flips frame_usable=False, detected_board=None
    status = WorkerStatus(
        detected_board=None,
        observation_seq=11,
        frame_usable=False,
        expected_node_id=id(session.katrain.game.current_node),
    )

    class DetailsWorker:
        def send_command(self, _cmd):
            pass

        def get_status(self):
            return status

        def poll_events(self):
            return []

    vision = VisionService(VisionServiceConfig())
    vision._worker = DetailsWorker()
    vision.bind_session("s1", session=session)
    app = _app(sm)
    phantom = ConfirmedMove(
        col=6,
        row=8,
        color=BLACK,
        observation_seq=10,
        binding_epoch=vision.binding_epoch,
        expected_revision=vision.expected_revision,
        expected_node_id=id(session.katrain.game.current_node),
    )

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", phantom, log))

    assert delay == 0.5
    assert session.katrain.plays == []


def test_legacy_observation_wrong_color_still_runs_parent_board_check():
    session = _make_real_local_session(game_type="free", black_human=True, white_human=False)
    sm = FakeSessionManager({"s1": session})
    vision = FakeVision()
    vision.detected_board = _board_with({(18 - 10, 10): BLACK, (18 - 11, 11): WHITE, (3, 3): WHITE})
    vision.observation_seq = 12
    app = _app(sm)

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", _confirmed(seq=11), log))

    assert delay == 0.5
    assert session.katrain.plays == []


def test_submitted_confirmed_move_handles_stub_without_expected_revision():
    from katrain.web.server import _submit_confirmed_move

    session = FakeSession(player_to_move="B")
    sm = FakeSessionManager({"s1": session})
    app = _app(sm)
    vision = FakeVision()
    stub_move = SimpleNamespace(col=3, row=3, color=BLACK, observation_seq=1, binding_epoch=1)

    delay = asyncio.run(_submit_confirmed_move(app, vision, "s1", stub_move, log))

    assert delay == 0.0
    assert session.katrain.plays == [(3, 15)]


def _make_platform_poller_session():
    from katrain.core.game import BaseGame
    from katrain.core.sgf_parser import Move
    from katrain.web.platforms.gateway import PlatformCommandGateway
    from katrain.web.platforms.manager import PlatformManager
    from katrain.web.platforms.models import PlatformGameContext

    class RealKatrain:
        def __init__(self):
            self.ai_ladder_commit_lock = threading.RLock()
            self.update_state_callback = None
            self.game = BaseGame(self, game_properties={"SZ": 19, "RU": "japanese"}, bypass_config=True)
            self.game.play(Move((10, 10), player="B"))
            self.game.play(Move((11, 11), player="W"))

        def config(self, *_):
            return None

        def get_state(self):
            return {
                "game_id": self.game.game_id,
                "current_node_id": id(self.game.current_node),
                "board_size": [19, 19],
                "player_to_move": self.game.current_node.next_player,
                "end_result": self.game.end_result,
                "stones": [[m.player, list(m.coords), None, i + 1] for i, m in enumerate(self.game.stones)],
            }

        def next_player_to_move(self):
            return self.game.current_node.next_player

        @property
        def next_player_info(self):
            return SimpleNamespace(player=self.game.current_node.next_player)

    session = FakeSession(player_to_move="B")
    session.katrain = RealKatrain()
    session.last_state = session.katrain.get_state()
    sm = FakeSessionManager({"s1": session})
    pm = PlatformManager(sm)
    pm._adapters["golaxy"] = SimpleNamespace(submit_engine_move=lambda *_: None, rebuild_engine_moves=lambda *_: None)
    ctx = PlatformGameContext(session_id="s1", platform="golaxy", remote_game_id="g1", my_color="B", is_engine=True)
    pm._active_games["g1"] = ctx
    pm._session_to_game["s1"] = "g1"

    gateway = PlatformCommandGateway(pm, sm)
    gateway_calls = []

    async def spy_play_move(sid, col, row, user_id=0, **kwargs):
        gateway_calls.append((sid, col, row, kwargs))
        return {"status": "ok"}

    gateway.play_move = spy_play_move
    return session, sm, gateway, gateway_calls


def _bind_details_vision(session, status):
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.service import VisionService

    class DetailsWorker:
        def send_command(self, _cmd):
            pass

        def get_status(self):
            return status

        def poll_events(self):
            return []

    vision = VisionService(VisionServiceConfig())
    vision._worker = DetailsWorker()
    vision.bind_session("s1", session=session)
    return vision


@pytest.mark.parametrize("mode", ["platform", "free_ai"])
def test_poller_allows_same_seq_transient_motion_race_when_stone_and_parent_valid(mode):
    from katrain.vision.ipc import WorkerStatus

    if mode == "platform":
        session, sm, gateway, gateway_calls = _make_platform_poller_session()
    else:
        session = _make_real_local_session(game_type="free", black_human=True, white_human=False)
        sm = FakeSessionManager({"s1": session})
        gateway = None
        gateway_calls = []

    node_id = id(session.katrain.game.current_node)
    valid_board = _board_with({(18 - 10, 10): BLACK, (18 - 11, 11): WHITE, (3, 3): BLACK})
    status = WorkerStatus(
        detected_board=valid_board,
        observation_seq=10,
        camera_stream_generation=1,
        camera_frame_seq=20,
        camera_frame_ts=123.0,
        frame_usable=False,
        frame_unusable_reason="motion",
        sync_state="synced",
        expected_node_id=node_id,
    )
    vision = _bind_details_vision(session, status)
    app = _app(sm, gateway=gateway, orchestrator=SimpleNamespace(board_caught_up=True))
    move = ConfirmedMove(
        col=3,
        row=3,
        color=BLACK,
        observation_seq=10,
        binding_epoch=vision.binding_epoch,
        expected_revision=vision.expected_revision,
        expected_node_id=node_id,
    )

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", move, log))

    assert delay == 0.0
    if mode == "platform":
        assert len(gateway_calls) == 1
        assert gateway_calls[0][:3] == SUBMITTED
    else:
        assert session.katrain.plays == [(3, 15)]


@pytest.mark.parametrize(
    ("case", "observed_seq", "move_seq", "reason", "sync_state", "board_mutation"),
    [
        ("observed_seq_newer", 11, 10, "motion", "synced", None),
        ("observed_seq_older", 9, 10, "motion", "synced", None),
        ("move_seq_zero_same_seq", 0, 0, "motion", "synced", None),
        ("move_seq_zero_nonzero_obs", 10, 0, "motion", "synced", None),
        ("no_board", 10, 10, "motion", "synced", "none"),
        ("stone_missing", 10, 10, "motion", "synced", "stone_missing"),
        ("wrong_color", 10, 10, "motion", "synced", "wrong_color"),
        ("missing_unrelated", 10, 10, "motion", "synced", "missing_unrelated"),
        ("stale_node", 10, 10, "motion", "synced", "stale_node"),
        ("sync_board_lost", 10, 10, "motion", "board_lost", None),
        ("sync_degraded", 10, 10, "motion", "degraded", None),
        ("sync_unbound", 10, 10, "motion", "unbound", None),
        ("sync_calibrating", 10, 10, "motion", "calibrating", None),
        ("sync_setup_in_progress", 10, 10, "motion", "setup_in_progress", None),
        ("reason_board_lost", 10, 10, "board_lost", "synced", None),
        ("reason_camera_dropout", 10, 10, "camera_dropout", "synced", None),
        ("reason_exposure", 10, 10, "exposure", "synced", None),
        ("reason_paused", 10, 10, "paused", "synced", None),
        ("reason_degraded", 10, 10, "degraded", "synced", None),
        ("reason_hint_gate", 10, 10, "hint_gate", "synced", None),
        ("reason_idle", 10, 10, "idle", "synced", None),
        ("reason_usb_recovery", 10, 10, "usb_recovery", "synced", None),
        ("reason_empty", 10, 10, "", "synced", None),
    ],
)
def test_poller_still_fails_closed_on_motion_race_edge_cases(
    case, observed_seq, move_seq, reason, sync_state, board_mutation
):
    from katrain.vision.ipc import WorkerStatus

    session, sm, gateway, gateway_calls = _make_platform_poller_session()
    node_id = id(session.katrain.game.current_node)
    board = _board_with({(18 - 10, 10): BLACK, (18 - 11, 11): WHITE, (3, 3): BLACK})
    if board_mutation == "none":
        board = None
    elif board_mutation == "stone_missing":
        board[3][3] = 0
    elif board_mutation == "wrong_color":
        board[3][3] = WHITE
    elif board_mutation == "missing_unrelated":
        board[18 - 10][10] = 0

    status = WorkerStatus(
        detected_board=board,
        observation_seq=observed_seq,
        camera_stream_generation=1,
        camera_frame_seq=20,
        camera_frame_ts=123.0,
        frame_usable=False,
        frame_unusable_reason=reason,
        sync_state=sync_state,
        expected_node_id=node_id,
    )
    vision = _bind_details_vision(session, status)
    app = _app(sm, gateway=gateway, orchestrator=SimpleNamespace(board_caught_up=True))
    move = ConfirmedMove(
        col=3,
        row=3,
        color=BLACK,
        observation_seq=move_seq,
        binding_epoch=vision.binding_epoch,
        expected_revision=vision.expected_revision,
        expected_node_id=(node_id + 1) if board_mutation == "stale_node" else node_id,
    )

    delay = asyncio.run(_handle_confirmed_move(app, vision, "s1", move, log))

    assert delay == 0.5, f"Expected 0.5s retry reject for {case}, got {delay}"
    assert gateway_calls == [], f"Expected zero submits for {case}, got {gateway_calls}"


def test_vision_move_poller_idle_sleep_is_20ms(monkeypatch):
    import katrain.web.server as server

    sleeps = []
    orig_sleep = asyncio.sleep

    async def fake_sleep(delay):
        sleeps.append(delay)
        await orig_sleep(0)
        raise asyncio.CancelledError

    monkeypatch.setattr(server.asyncio, "sleep", fake_sleep)
    vision = SimpleNamespace(bound_session_id="s1", get_confirmed_move=lambda: None)
    app = SimpleNamespace(state=SimpleNamespace(vision=vision, hardware_recovery_gate=None))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(server._vision_move_poller(app))

    assert sleeps == [0.02]


def test_validate_physical_submission_rejects_paused_even_when_board_preserved():
    from katrain.vision.ipc import WorkerStatus
    from katrain.web.server import _validate_physical_submission

    session, sm, _gateway, _calls = _make_platform_poller_session()
    node_id = id(session.katrain.game.current_node)
    board = _board_with({(18 - 10, 10): BLACK, (18 - 11, 11): WHITE, (5, 5): BLACK})
    status = WorkerStatus(
        detected_board=board,
        observation_seq=12,
        camera_stream_generation=1,
        camera_frame_seq=24,
        camera_frame_ts=123.0,
        frame_usable=False,
        frame_unusable_reason="paused",
        sync_state="synced",
        expected_node_id=node_id,
    )
    vision = _bind_details_vision(session, status)
    app = _app(sm, orchestrator=SimpleNamespace(board_caught_up=True))
    val_res = _validate_physical_submission(
        app,
        vision,
        "s1",
        session,
        5,
        5,
        BLACK,
        expected_node_id=node_id,
        expected_color="B",
        binding_epoch=vision.binding_epoch,
        expected_revision=vision.expected_revision,
        move_seq=status.observation_seq,
    )
    assert val_res.ok is False
    assert val_res.reason == "observation_unusable"
