"""Task 3 (§13 Phase 3): POST /{platform}/engine/analysis endpoint tests.

Covers the endpoint (platforms.py) + PlatformManager.engine_analysis delegate that
wire the Task-2 GolaxyAdapter.engine_analysis(game_id, kind) over HTTP. Mirrors the
fake-manager + FastAPI TestClient pattern from test_platforms_engine_start.py for
the endpoint-boundary cases, and additionally exercises the REAL PlatformManager's
session_id -> game_id resolution (the mapping logic this task adds) with a stub
adapter, so that logic isn't mocked away.

The physical options tests verify device revision, session binding, and the
core-to-sensor coordinate conversion of authorized ranked hints.
"""

import dataclasses
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from katrain.web.api.v1.endpoints.auth import require_writable_user
from katrain.web.platforms.golaxy.adapter import (
    AreaAnalysis,
    Candidate,
    JudgeAnalysis,
    JudgePoint,
    OptionsAnalysis,
    OwnershipPoint,
    Point,
    VariationAnalysis,
)
from katrain.web.platforms.golaxy.engine_client import QuotaExhausted
from katrain.web.platforms.manager import PlatformManager
from katrain.web.platforms.models import PlatformGameContext
from katrain.web.server import create_app


class _User:
    id = 1


def _area_result():
    return AreaAnalysis(ownership=[OwnershipPoint(col=3, row=4, value=0.87)], winrate=0.61, delta=1.2)


def _options_result():
    return OptionsAnalysis(candidates=[Candidate(col=2, row=2, prob=0.5, winrate=0.55, delta=0.3)])


def _variation_result():
    return VariationAnalysis(sequence=[Point(col=15, row=3)], winrate=0.48, delta=-0.4)


def _judge_result():
    return JudgeAnalysis(ownership=[JudgePoint(col=0, row=0, owner="B")], winner="B", delta=6.5)


RESULT_BY_KIND = {
    "area": _area_result,
    "options": _options_result,
    "variation": _variation_result,
    "judge": _judge_result,
}


# --- FakeManager / FakeAdapter (endpoint-boundary tests) -------------------- #


class FakeAdapter:
    """Stand-in for GolaxyAdapter with just the attributes the endpoint reads."""

    def __init__(self, is_connected=True, supports_engine_play=True):
        self.is_connected = is_connected
        self.supports_engine_play = supports_engine_play


class FakeManager:
    def __init__(self, adapter=None):
        self._adapter = adapter
        self.engine_analysis = AsyncMock()

    def get_adapter(self, name):
        return self._adapter

    def get_game_context(self, session_id):
        return getattr(self, "_hint_context", None)


def _build_app(manager):
    app = create_app(enable_engine=False)
    app.state.platform_manager = manager
    app.dependency_overrides[require_writable_user] = lambda: _User()
    return app


def _client(app):
    return AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1:8081", headers={"Origin": "http://127.0.0.1:8081"}
    )


# --- success per kind -------------------------------------------------------- #


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["area", "options", "variation"])
async def test_engine_analysis_success_per_kind(kind):
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.return_value = RESULT_BY_KIND[kind]()
    app = _build_app(mgr)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-1", "kind": kind},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["kind"] == kind
    expected = dataclasses.asdict(RESULT_BY_KIND[kind]())
    assert body["data"] == expected
    mgr.engine_analysis.assert_awaited_once_with("golaxy", "sess-1", kind)


@pytest.mark.asyncio
async def test_engine_analysis_area_data_point_survives_roundtrip():
    """Assert a decoded point value actually survives the asdict/JSON round-trip
    (not just top-level keys)."""
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.return_value = _area_result()
    app = _build_app(mgr)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-1", "kind": "area"},
        )
    assert r.status_code == 200, r.text
    point = r.json()["data"]["ownership"][0]
    assert point == {"col": 3, "row": 4, "value": 0.87}


# --- QuotaExhausted -> 200 {ok:false, reason:"insufficient"} ------------------ #


@pytest.mark.asyncio
async def test_engine_analysis_quota_exhausted_returns_200_insufficient():
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.side_effect = QuotaExhausted("no quota left")
    app = _build_app(mgr)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-1", "kind": "options"},
        )
    assert r.status_code == 200, r.text  # NOT a 5xx
    assert r.json() == {"ok": False, "reason": "insufficient", "kind": "options"}


# --- invalid kind -> 422 ------------------------------------------------------ #


@pytest.mark.asyncio
async def test_engine_analysis_invalid_kind_422():
    mgr = FakeManager(adapter=FakeAdapter())
    app = _build_app(mgr)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-1", "kind": "winrate"},
        )
    assert r.status_code == 422, r.text
    mgr.engine_analysis.assert_not_awaited()


# --- unknown/expired session -> 404 ------------------------------------------ #


@pytest.mark.asyncio
async def test_engine_analysis_unknown_session_404():
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.side_effect = KeyError("sess-unknown")
    app = _build_app(mgr)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-unknown", "kind": "area"},
        )
    assert r.status_code == 404, r.text


# --- not connected / unknown platform -> 400 --------------------------------- #


@pytest.mark.asyncio
async def test_engine_analysis_not_connected_400():
    mgr = FakeManager(adapter=FakeAdapter(is_connected=False))
    app = _build_app(mgr)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-1", "kind": "area"},
        )
    assert r.status_code == 400, r.text
    mgr.engine_analysis.assert_not_awaited()


@pytest.mark.asyncio
async def test_engine_analysis_unknown_platform_400():
    mgr = FakeManager(adapter=None)
    app = _build_app(mgr)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-1", "kind": "area"},
        )
    assert r.status_code == 400, r.text
    mgr.engine_analysis.assert_not_awaited()


@pytest.mark.asyncio
async def test_engine_analysis_unsupported_engine_play_400():
    mgr = FakeManager(adapter=FakeAdapter(supports_engine_play=False))
    app = _build_app(mgr)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-1", "kind": "area"},
        )
    assert r.status_code == 400, r.text
    mgr.engine_analysis.assert_not_awaited()


# --- real PlatformManager: session_id -> game_id -> adapter resolution ------- #
#
# The cases above stub pm.engine_analysis directly, which would mock away the
# very mapping this task adds. These exercise the REAL PlatformManager.


class RealAdapterStub:
    """Stand-in GolaxyAdapter for the real-manager tests: only implements what
    PlatformManager.engine_analysis touches (is_connected/supports_engine_play
    at the endpoint layer, engine_analysis at the manager layer)."""

    platform_name = "golaxy"
    is_connected = True
    supports_engine_play = True

    def __init__(self):
        self.engine_analysis = AsyncMock(return_value=_area_result())


def _real_manager_with_engine_game(session_id="sess-real", game_id="golaxy-engine-1", is_engine=True):
    pm = PlatformManager(session_manager=None)
    adapter = RealAdapterStub()
    pm._adapters["golaxy"] = adapter
    # Task 4.5: golaxy is "owned" by _User (id=1) below — require_platform_owner
    # now gates this endpoint, so a real PlatformManager with no recorded owner
    # would 403 every request here.
    pm._platform_user_ids["golaxy"] = _User.id
    pm._session_to_game[session_id] = game_id
    pm._active_games[game_id] = PlatformGameContext(
        session_id=session_id, platform="golaxy", remote_game_id=game_id, is_engine=is_engine
    )
    return pm, adapter


@pytest.mark.asyncio
async def test_engine_analysis_real_manager_resolves_session_to_game():
    pm, adapter = _real_manager_with_engine_game(session_id="sess-real", game_id="golaxy-engine-1")
    app = create_app(enable_engine=False)
    app.state.platform_manager = pm
    app.dependency_overrides[require_writable_user] = lambda: _User()
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-real", "kind": "area"},
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["data"] == dataclasses.asdict(_area_result())
    # session_id was resolved to the engine game_id, NOT passed through raw.
    adapter.engine_analysis.assert_awaited_once_with("golaxy-engine-1", "area")


@pytest.mark.asyncio
async def test_engine_analysis_real_manager_unknown_session_404():
    pm, adapter = _real_manager_with_engine_game()
    app = create_app(enable_engine=False)
    app.state.platform_manager = pm
    app.dependency_overrides[require_writable_user] = lambda: _User()
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "no-such-session", "kind": "area"},
        )
    assert r.status_code == 404, r.text
    adapter.engine_analysis.assert_not_awaited()


@pytest.mark.asyncio
async def test_engine_analysis_real_manager_non_engine_context_404():
    """A session mapped to a non-engine (regular platform) game must not
    resolve as an engine game."""
    pm, adapter = _real_manager_with_engine_game(is_engine=False)
    app = create_app(enable_engine=False)
    app.state.platform_manager = pm
    app.dependency_overrides[require_writable_user] = lambda: _User()
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-real", "kind": "area"},
        )
    assert r.status_code == 404, r.text
    adapter.engine_analysis.assert_not_awaited()


# --- direct manager unit tests (no HTTP layer) ------------------------------- #


@pytest.mark.asyncio
async def test_manager_engine_analysis_unknown_platform_raises_valueerror():
    pm, _adapter = _real_manager_with_engine_game()
    with pytest.raises(ValueError):
        await pm.engine_analysis("not-golaxy", "sess-real", "area")


@pytest.mark.asyncio
async def test_manager_engine_analysis_delegates_kind_through():
    pm, adapter = _real_manager_with_engine_game()
    adapter.engine_analysis.return_value = _judge_result()
    result = await pm.engine_analysis("golaxy", "sess-real", "judge")
    assert result == _judge_result()
    adapter.engine_analysis.assert_awaited_once_with("golaxy-engine-1", "judge")


# --- Task 10: 支招 (options) -> physical board white-hint tie-in --------------- #


class FakeOrchestrator:
    def __init__(self):
        self.shown = None
        self._raise = None

    def raise_on_show_hint(self, exc):
        self._raise = exc

    async def show_ranked_hint(self, points, *, position_is_current, **kwargs):
        if self._raise is not None:
            raise self._raise
        assert position_is_current()
        self.shown = points
        return True


class FakeVision:
    expected_revision = 1

    def __init__(self, bound_session_id=None):
        self.bound_session_id = bound_session_id

    def capture_binding_source(self, session_id, session):
        return session_id

    def source_is_current(self, source):
        return self.bound_session_id == source


class _FakeNode:
    """Distinct identity per instance -- id() is the position token."""


class FakeGame:
    board_size = (19, 19)
    game_id = "platform-game"
    stones = ()
    end_result = None

    def __init__(self):
        self.current_node = _FakeNode()

    def advance_node(self):
        """Simulate a move/undo landing on a new node."""
        self.current_node = _FakeNode()


class FakeKatrainForBoard:
    analysis_allowed = True

    def __init__(self):
        self.game = FakeGame()
        self.ai_ladder_commit_lock = threading.RLock()


class FakeSessionForBoard:
    user_id = 1

    def __init__(self):
        self.katrain = FakeKatrainForBoard()
        self.lock = threading.Lock()


class FakeBoardSessionManager:
    def __init__(self, session):
        self._session = session

    def get_session(self, sid):
        if self._session is None:
            raise KeyError(sid)
        return self._session


def _build_app_with_board(manager, vision=None, orchestrator=None, session=None, session_manager=None):
    app = _build_app(manager)
    if isinstance(manager, FakeManager):
        manager._hint_context = PlatformGameContext("sess-1", "golaxy", "engine-1", is_engine=True)
    app.state.geometry = SimpleNamespace(points=SimpleNamespace(shape=(19, 19, 2)))
    app.state.vision = vision
    app.state.physical_play = orchestrator
    app.state.session_manager = session_manager if session_manager is not None else FakeBoardSessionManager(session)
    return app


def _options_result_two_candidates():
    # Gold standard (operative frame rule -- see CLAUDE.md / final-review adjudication):
    # `Candidate.row`/`.col` are core/GTP frame, row 0 = BOTTOM (the same (col,row)
    # space Board.tsx uses for gameState.stones; AI moves from this same decoder are
    # played into the core game with no flip). The LED chain needs vision frame,
    # row 0 = TOP, so `_maybe_show_hint` must flip: vision_row = board_size-1-core_row.
    # board_size=19 here (FakeGame.board_size below) -> col=3,row=15 (core) flips to
    # vision (3,3); col=3,row=3 (core) flips to vision (15,3).
    return OptionsAnalysis(
        candidates=[
            Candidate(col=3, row=15, prob=0.6, winrate=0.6, delta=0.1),
            Candidate(col=3, row=3, prob=0.4, winrate=0.5, delta=-0.1),
        ]
    )


def _options_request(session):
    game = session.katrain.game
    return {
        "session_id": "sess-1",
        "kind": "options",
        "lamps": {
            "channel": str(uuid4()),
            "revision": 1,
            "game_id": game.game_id,
            "current_node_id": id(game.current_node),
        },
    }


@pytest.mark.asyncio
async def test_options_bound_and_unchanged_shows_hint_gold_standard():
    session = FakeSessionForBoard()
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.return_value = _options_result_two_candidates()
    orchestrator = FakeOrchestrator()
    vision = FakeVision(bound_session_id="sess-1")
    app = _build_app_with_board(mgr, vision=vision, orchestrator=orchestrator, session=session)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json=_options_request(session),
        )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    # Flipped from core (col=3,row=15) and (col=3,row=3) into vision frame: see
    # _options_result_two_candidates's comment above.
    assert orchestrator.shown == [(3, 3), (15, 3)]


@pytest.mark.asyncio
async def test_options_position_changed_during_await_drops_hint():
    session = FakeSessionForBoard()
    mgr = FakeManager(adapter=FakeAdapter())

    async def _mutate_then_return(*_args, **_kwargs):
        session.katrain.game.advance_node()  # simulate a move landing mid-await
        return _options_result_two_candidates()

    mgr.engine_analysis = AsyncMock(side_effect=_mutate_then_return)
    orchestrator = FakeOrchestrator()
    vision = FakeVision(bound_session_id="sess-1")
    app = _build_app_with_board(mgr, vision=vision, orchestrator=orchestrator, session=session)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json=_options_request(session),
        )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True  # analysis result unaffected by the dropped hint
    assert orchestrator.shown is None


@pytest.mark.asyncio
async def test_options_rebound_to_other_session_during_await_drops_hint():
    session = FakeSessionForBoard()
    mgr = FakeManager(adapter=FakeAdapter())
    vision = FakeVision(bound_session_id="sess-1")

    async def _rebind_then_return(*_args, **_kwargs):
        vision.bound_session_id = "sess-2"  # 换绑 during the await
        return _options_result_two_candidates()

    mgr.engine_analysis = AsyncMock(side_effect=_rebind_then_return)
    orchestrator = FakeOrchestrator()
    app = _build_app_with_board(mgr, vision=vision, orchestrator=orchestrator, session=session)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json=_options_request(session),
        )
    assert r.status_code == 200, r.text
    assert orchestrator.shown is None


@pytest.mark.asyncio
async def test_options_unbound_session_no_hint():
    session = FakeSessionForBoard()
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.return_value = _options_result_two_candidates()
    orchestrator = FakeOrchestrator()
    vision = FakeVision(bound_session_id=None)  # not bound to any session
    app = _build_app_with_board(mgr, vision=vision, orchestrator=orchestrator, session=session)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json=_options_request(session),
        )
    assert r.status_code == 200, r.text
    assert orchestrator.shown is None


@pytest.mark.asyncio
async def test_non_options_kind_never_shows_hint_even_when_bound():
    session = FakeSessionForBoard()
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.return_value = _area_result()
    orchestrator = FakeOrchestrator()
    vision = FakeVision(bound_session_id="sess-1")
    app = _build_app_with_board(mgr, vision=vision, orchestrator=orchestrator, session=session)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json={"session_id": "sess-1", "kind": "area"},
        )
    assert r.status_code == 200, r.text
    assert orchestrator.shown is None


@pytest.mark.asyncio
async def test_options_no_orchestrator_present_no_crash():
    session = FakeSessionForBoard()
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.return_value = _options_result_two_candidates()
    vision = FakeVision(bound_session_id="sess-1")
    app = _build_app_with_board(mgr, vision=vision, orchestrator=None, session=session)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json=_options_request(session),
        )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True


@pytest.mark.asyncio
async def test_options_quota_exhausted_7003_no_hint_and_no_crash():
    session = FakeSessionForBoard()
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.side_effect = QuotaExhausted("item is not sufficient (7003)")
    orchestrator = FakeOrchestrator()
    vision = FakeVision(bound_session_id="sess-1")
    app = _build_app_with_board(mgr, vision=vision, orchestrator=orchestrator, session=session)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json=_options_request(session),
        )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": False, "reason": "insufficient", "kind": "options"}
    assert orchestrator.shown is None


@pytest.mark.asyncio
async def test_options_show_hint_raises_does_not_break_response():
    session = FakeSessionForBoard()
    mgr = FakeManager(adapter=FakeAdapter())
    mgr.engine_analysis.return_value = _options_result_two_candidates()
    orchestrator = FakeOrchestrator()
    orchestrator.raise_on_show_hint(RuntimeError("LED serial write failed"))
    vision = FakeVision(bound_session_id="sess-1")
    app = _build_app_with_board(mgr, vision=vision, orchestrator=orchestrator, session=session)
    async with _client(app) as ac:
        r = await ac.post(
            "/api/v1/platforms/golaxy/engine/analysis",
            json=_options_request(session),
        )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["data"]["candidates"]  # analysis payload still returned intact


class JudgeKatrain:
    def __init__(self):
        self.game = SimpleNamespace(current_node=SimpleNamespace(end_state=None), end_result=None, board_size=(19, 19))
        self.updated = False

    def _commit_end_state(self, result, *, node=None):
        assert node is self.game.current_node
        self.game.current_node.end_state = result
        self.game.end_result = result

    def get_state(self):
        return {"end_result": self.game.end_result}

    def update_state(self):
        self.updated = True


class JudgeManager(FakeManager):
    def __init__(self):
        super().__init__(adapter=FakeAdapter())
        self.context = SimpleNamespace(remote_game_id="g1", is_engine=True, is_pending=False)
        self.end_platform_game = AsyncMock()

    def get_game_context(self, session_id):
        return self.context


def _judge_app(winner="B", delta=6):
    mgr = JudgeManager()
    mgr.engine_analysis.return_value = JudgeAnalysis(ownership=[], winner=winner, delta=delta)
    session = SimpleNamespace(lock=threading.Lock(), katrain=JudgeKatrain(), game_ended=False, last_state=None)
    app = _build_app_with_board(mgr, session=session)
    app.state.physical_play = None
    return app, mgr, session


async def _post_judge(app):
    async with _client(app) as ac:
        return await ac.post("/api/v1/platforms/golaxy/engine/analysis", json={"session_id": "sess-1", "kind": "judge"})


@pytest.mark.asyncio
async def test_judge_undecided_keeps_game_playing(monkeypatch):
    from katrain.web import server

    save = AsyncMock()
    monkeypatch.setattr(server, "_record_platform_engine_game", save)
    app, mgr, session = _judge_app(winner="U", delta=0)

    response = await _post_judge(app)

    assert response.status_code == 200, response.text
    assert response.json()["ended"] is False
    assert response.json()["state"]["end_result"] is None
    assert session.game_ended is False
    save.assert_not_awaited()
    mgr.end_platform_game.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("winner,delta,expected", [("B", 6, "B+3"), ("W", 5, "W+2.5"), ("D", 0, "0")])
async def test_judge_decided_commits_saves_and_returns_state(monkeypatch, winner, delta, expected):
    from katrain.web import server

    save = AsyncMock()
    monkeypatch.setattr(server, "_record_platform_engine_game", save)
    app, mgr, session = _judge_app(winner=winner, delta=delta)

    response = await _post_judge(app)

    assert response.status_code == 200, response.text
    assert response.json()["ended"] is True
    assert response.json()["state"]["end_result"] == expected
    assert session.game_ended is True
    assert session.katrain.updated is True
    save.assert_awaited_once()
    mgr.end_platform_game.assert_awaited_once_with("g1", expected)


@pytest.mark.asyncio
async def test_judge_position_changed_during_await_does_not_commit(monkeypatch):
    from katrain.web import server

    save = AsyncMock()
    monkeypatch.setattr(server, "_record_platform_engine_game", save)
    app, mgr, session = _judge_app()

    async def advance(*_args):
        session.katrain.game.current_node = SimpleNamespace(end_state=None)
        return JudgeAnalysis(ownership=[], winner="B", delta=6)

    mgr.engine_analysis.side_effect = advance
    response = await _post_judge(app)

    assert response.status_code == 409, response.text
    assert session.katrain.game.end_result is None
    save.assert_not_awaited()
    mgr.end_platform_game.assert_not_awaited()


@pytest.mark.asyncio
async def test_judge_inflight_engine_move_does_not_commit(monkeypatch):
    from katrain.web import server

    save = AsyncMock()
    monkeypatch.setattr(server, "_record_platform_engine_game", save)
    app, mgr, session = _judge_app()
    mgr.context.is_pending = True

    response = await _post_judge(app)

    assert response.status_code == 409, response.text
    assert session.katrain.game.end_result is None
    save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("delta", [None, "6", float("nan"), 0])
async def test_judge_malformed_score_does_not_invent_result(monkeypatch, delta):
    from katrain.web import server

    save = AsyncMock()
    monkeypatch.setattr(server, "_record_platform_engine_game", save)
    app, mgr, session = _judge_app(delta=delta)

    response = await _post_judge(app)

    assert response.status_code == 502, response.text
    assert session.katrain.game.end_result is None
    save.assert_not_awaited()
    mgr.end_platform_game.assert_not_awaited()


@pytest.mark.asyncio
async def test_judge_undecided_points_blink_in_vision_frame(monkeypatch):
    from katrain.web import server

    monkeypatch.setattr(server, "_record_platform_engine_game", AsyncMock())
    app, mgr, _session = _judge_app(winner="U", delta=0)
    mgr.engine_analysis.return_value = JudgeAnalysis(
        ownership=[JudgePoint(col=3, row=15, owner="U"), JudgePoint(col=4, row=4, owner="B")],
        winner="U",
        delta=0,
    )
    attention = SimpleNamespace(show_attention=MagicMock(), clear_attention=MagicMock())
    app.state.physical_play = attention
    app.state.vision = FakeVision(bound_session_id="sess-1")

    response = await _post_judge(app)

    assert response.status_code == 200, response.text
    attention.show_attention.assert_called_once_with([(3, 3)], source="judge")
    attention.clear_attention.assert_not_called()


@pytest.mark.asyncio
async def test_judge_with_no_undecided_points_clears_attention(monkeypatch):
    from katrain.web import server

    monkeypatch.setattr(server, "_record_platform_engine_game", AsyncMock())
    app, mgr, _session = _judge_app(winner="U", delta=0)
    mgr.engine_analysis.return_value = JudgeAnalysis(
        ownership=[JudgePoint(col=3, row=15, owner="B")],
        winner="U",
        delta=0,
    )
    attention = SimpleNamespace(show_attention=MagicMock(), clear_attention=MagicMock())
    app.state.physical_play = attention
    app.state.vision = FakeVision(bound_session_id="sess-1")

    response = await _post_judge(app)

    assert response.status_code == 200, response.text
    attention.show_attention.assert_not_called()
    attention.clear_attention.assert_called_once_with("judge")
