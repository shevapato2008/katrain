"""Hint gating matrix (PRD D3) + endpoint behaviour with fake router/orchestrator."""

from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI
from fastapi.testclient import TestClient

from katrain.web.api.v1.endpoints import hint
from katrain.web.api.v1.endpoints.auth import get_current_user
from katrain.web.core.hint_gate import DefaultHintGate
from katrain.web.core.physical_play import PhysicalPlayConfig


class TestDefaultHintGate:
    def test_free_allowed_with_engine(self):
        d = DefaultHintGate("cloud").check(game_type="free", user_id=None)
        assert d.allowed and d.engine == "cloud"

    def test_ranked_denied(self):
        d = DefaultHintGate("local").check(game_type="ranked", user_id=1)
        assert not d.allowed and d.reason == "ranked_forbidden"

    def test_engine_off_denied(self):
        d = DefaultHintGate("off").check(game_type="free", user_id=1)
        assert not d.allowed and d.reason == "disabled"


class FakeRouter:
    def __init__(self):
        self.payloads = []

    async def route(self, payload):
        self.payloads.append(payload)
        return {
            "engine": "local",
            "moveInfos": [
                {"move": "Q16", "order": 0, "winrate": 0.61, "scoreLead": 2.3, "visits": 100},
                {"move": "D4", "order": 1, "winrate": 0.58, "scoreLead": 1.9, "visits": 80},
                {"move": "pass", "order": 2, "winrate": 0.5, "scoreLead": 0.0, "visits": 10},
                {"move": "C3", "order": 3, "winrate": 0.55, "scoreLead": 1.0, "visits": 60},
            ],
        }


class FakeOrch:
    def __init__(self):
        self.shown = None
        self.owner = None
        self.revoked = []

    def revoke_ranked_hint(self, *, owner):
        if self.owner != owner:
            return False
        self.revoked.append(owner)
        return True

    async def show_ranked_hint(self, points, *, owner, position_is_current, report=False, replace_owner=None):
        assert position_is_current()
        self.shown = points
        self.owner = owner
        return True

    async def dismiss_ranked_hint(self, *, owner):
        if self.owner != owner:
            return False
        self.shown = None
        self.owner = None
        return True


class FakeMove:
    def __init__(self, player, gtp):
        self.player, self._gtp = player, gtp

    def gtp(self):
        return self._gtp


class FakeNode:
    def __init__(self):
        self.moves = []
        self.placements = []
        self.clear_placements = []
        self.ruleset = "chinese"
        self.initial_player = "B"
        self.nodes_from_root = [self]
        self.properties = {"GM": ["1"], "FF": ["4"], "SZ": ["19"]}

    @staticmethod
    def _escape_value(v: str) -> str:
        return v


class FakeGame:
    board_size = (19, 19)
    game_id = "g1"
    stones = ()
    end_result = None
    komi = 7.5

    def __init__(self):
        self.current_node = FakeNode()


class FakeKatrain:
    def __init__(self, game_type="free"):
        self.game_type = game_type
        self.analysis_allowed = game_type not in ("rated", "ranked")
        self.game = FakeGame()
        self.ai_ladder_commit_lock = nullcontext()


class FakeSession:
    def __init__(self, game_type="free"):
        self.katrain = FakeKatrain(game_type)
        self.user_id = 1
        self.lock = nullcontext()


class FakeManager:
    def __init__(self, session):
        self._s = session

    def get_session(self, sid):
        return self._s


class FakeVision:
    bound_session_id = "s1"
    expected_revision = 1

    def capture_binding_source(self, session_id, session):
        return session_id

    def source_is_current(self, source):
        return self.bound_session_id == source


def _client(session, engine="local", authenticated=True):
    app = FastAPI()
    app.include_router(hint.router, prefix="/hint")
    app.state.session_manager = FakeManager(session)
    app.state.router = FakeRouter()
    app.state.physical_play = FakeOrch()
    app.state.geometry = SimpleNamespace(points=SimpleNamespace(shape=(19, 19, 2)))
    app.state.vision = FakeVision()
    app.state.physical_play_config = PhysicalPlayConfig(hint_engine=engine, hint_top_n=3)
    app.state.hint_gate = DefaultHintGate(engine)
    if authenticated:
        app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    return TestClient(app, base_url="http://127.0.0.1:8081", client=("127.0.0.1", 4451))


class TestHintEndpoint:
    def test_requires_authentication(self):
        c = _client(FakeSession("free"), authenticated=False)
        assert c.post("/hint", json={"session_id": "s1"}).status_code == 401

    def test_free_game_returns_topn_and_lights_same_source_once(self):
        session = FakeSession("free")
        c = _client(session)
        lamps = {
            "channel": str(uuid4()),
            "revision": 1,
            "game_id": "g1",
            "current_node_id": id(session.katrain.game.current_node),
        }
        r = c.post("/hint", json={"session_id": "s1", "lamps": lamps}, headers={"Origin": str(c.base_url).rstrip("/")})
        assert r.status_code == 200
        body = r.json()
        assert [m["gtp"] for m in body["moves"]] == ["Q16", "D4", "C3"]  # pass 被跳过，补足 top3
        assert body["moves"][0]["vision_rc"] == [3, 15]  # Q16: x=15,y=15 -> row 3, col 15
        assert c.app.state.physical_play.shown == [(3, 15), (15, 3), (16, 2)]
        assert body["timeout_s"] == 30.0
        assert body["physical_lamps"] is True
        assert len(c.app.state.router.payloads) == 1
        assert c.post("/hint/dismiss", json={}).json()["physical_lamps"] is False
        assert c.app.state.physical_play.owner is not None
        release = {key: lamps[key] for key in ("channel", "revision")}
        assert c.post("/hint/dismiss", json=release, headers={"Origin": str(c.base_url).rstrip("/")}).json()[
            "physical_lamps"
        ]
        assert c.app.state.physical_play.shown is None

    def test_cloud_engine_marks_payload_is_analysis(self):
        # hint_engine='cloud' => is_analysis=True => RequestRouter prefers the cloud GPU
        # (Wave B #4: 支招 is an analysis query). Router degrades to local if no cloud client.
        c = _client(FakeSession("free"), engine="cloud")
        assert c.post("/hint", json={"session_id": "s1"}).status_code == 200
        assert c.app.state.router.payloads[0]["is_analysis"] is True

    def test_local_engine_keeps_payload_local(self):
        c = _client(FakeSession("free"), engine="local")
        assert c.post("/hint", json={"session_id": "s1"}).status_code == 200
        assert c.app.state.router.payloads[0]["is_analysis"] is False

    def test_ranked_rejected_server_side(self):
        c = _client(FakeSession("ranked"))
        r = c.post("/hint", json={"session_id": "s1"})
        assert r.status_code == 403

    def test_engine_off_rejected(self):
        c = _client(FakeSession("free"), engine="off")
        assert c.post("/hint", json={"session_id": "s1"}).status_code == 403

    def test_unscoped_requests_do_not_write_physical_lamps(self):
        c = _client(FakeSession("free"))
        assert c.post("/hint", json={"session_id": "s1"}).json()["physical_lamps"] is False
        assert c.post("/hint/dismiss").json()["physical_lamps"] is False
        assert c.post("/hint/show", json={"points": [[3, 15], [15, 3], [16, 2]]}).status_code == 422
        assert c.app.state.physical_play.shown is None

    def test_handicap_payload_includes_initial_stones_and_player(self):
        # 评审 Codex I2：payload 须镜像 engine.py 语义（placements + initialPlayer）
        c = _client(FakeSession("free"))
        node = c.app.state.session_manager._s.katrain.game.current_node
        node.placements = [FakeMove("B", "D4"), FakeMove("B", "Q16")]
        node.initial_player = "W"
        assert c.post("/hint", json={"session_id": "s1"}).status_code == 200
        payload = c.app.state.router.payloads[0]
        assert payload["initialStones"] == [["B", "D4"], ["B", "Q16"]]
        assert payload["initialPlayer"] == "W"

    def test_clear_placements_rejected(self):
        # AE（清除摆子）KaTrain 自己的查询构造器也拒绝（engine.py:127 "TODO: support these"）
        c = _client(FakeSession("free"))
        node = c.app.state.session_manager._s.katrain.game.current_node
        node.clear_placements = [FakeMove("B", "D4")]
        assert c.post("/hint", json={"session_id": "s1"}).status_code == 400


@pytest.mark.parametrize("metric, recommendation", [("playSelectionValue", 1 / 11), ("visits", 1 / 11), (None, None)])
def test_requested_seven_use_complete_candidate_denominator(metric, recommendation):
    client = _client(FakeSession())
    moves = ["Q16", "pass", "Q16", "Z99", "D10", "C3", "A1", "B2", "E5", "F6", "G7"]

    async def analyze(_payload):
        return {
            "moveInfos": [
                {"move": move, "order": order, **({metric: 1} if metric else {})}
                for order, move in reversed(list(enumerate(moves)))
            ]
        }

    client.app.state.router.route = analyze
    result = client.post("/hint", json={"session_id": "s1", "top_n": 7})
    assert result.status_code == 200, result.text
    candidates = result.json()["moves"]
    assert [move["gtp"] for move in candidates] == ["Q16", "D10", "C3", "A1", "B2", "E5", "F6"]
    assert candidates[0]["recommendation"] == recommendation
    assert candidates[1]["vision_rc"] == [9, 3]


@pytest.mark.parametrize("kind", ("personal", "professional"))
def test_saved_position_uses_source_candidates_and_follow_up_dismiss(kind):
    import hashlib
    from unittest.mock import AsyncMock

    c = _client(FakeSession("free"))
    sgf = "(;SZ[19]AB[pd];W[dd];B[cc])"
    moves = [
        {"move_number": 0, "winrate": 0.5, "score_lead": 0, "top_moves": [{"move": "T19"}]},
        {"move_number": 1, "winrate": 0.5, "score_lead": 0, "top_moves": [{"move": "T19"}]},
        {
            "move_number": 1,
            "winrate": 0.5,
            "score_lead": 0,
            "top_moves": [{"move": move} for move in ("Q16", "D16", "pass", "D10", "d10", "Q4")],
        },
    ]
    game = {"sgf_content": sgf}
    dispatcher = c.app.state.repository_dispatcher = SimpleNamespace(
        reports_get=AsyncMock(return_value={"status": "completed", "user_game_id": "recorded"}),
        reports_moves=AsyncMock(return_value=moves),
        user_games_get=AsyncMock(return_value=game),
        kifu_get_analysis=AsyncMock(
            return_value={
                "status": "completed",
                "parameters_valid": True,
                "moves": moves,
                "sgf_sha256": hashlib.sha256(sgf.encode()).hexdigest(),
            },
        ),
        kifu_get_album=AsyncMock(return_value=game),
    )
    headers = {"Origin": str(c.base_url).rstrip("/")}
    lease = {"channel": str(uuid4()), "revision": 1}
    response = c.post(
        "/hint/show", json={"kind": kind, "report_id": 17, "move_number": 1, "lease": lease}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["physical_lamps"]
    assert c.app.state.physical_play.shown == [(9, 3), (15, 15)]
    assert not c.app.state.router.payloads
    if kind == "personal":
        dispatcher.reports_moves.assert_awaited_once_with(17, expected_user_id=1)
    else:
        dispatcher.kifu_get_analysis.assert_awaited_once_with(17)
    assert c.post("/hint/dismiss", json=lease, headers=headers).json()["physical_lamps"]
    assert c.app.state.physical_play.shown is None


def test_paid_show_reuses_owned_result_matching_current_fingerprint(monkeypatch):
    from unittest.mock import AsyncMock

    from katrain.web.core.billing_input import canonical_analysis_input

    session = FakeSession("free")
    c = _client(session)
    sgf = "(;GM[1]FF[4]SZ[19])"
    fingerprint = canonical_analysis_input(sgf, "position", "normal")["fingerprint"]
    receipt = {
        "state": "succeeded",
        "profile": "normal",
        "fingerprint": fingerprint,
        "result": {"moves": [{"move": "D10"}, {"move": "Q4"}]},
    }
    getter = AsyncMock(return_value=receipt)
    monkeypatch.setattr(hint.paid_analysis, "get_position", getter)
    lease = {
        "channel": str(uuid4()),
        "revision": 1,
        "game_id": "g1",
        "current_node_id": id(session.katrain.game.current_node),
    }
    source = {"kind": "paid", "session_id": "s1", "position_key": fingerprint, "operation_id": "123", "lease": lease}
    headers = {"Origin": str(c.base_url).rstrip("/")}
    response = c.post("/hint/show", json=source, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["physical_lamps"]
    assert c.app.state.physical_play.shown == [(9, 3), (15, 15)]
    assert getter.await_args.args[0] == "123"
    assert getter.await_args.args[3].id == 1
    assert not c.app.state.router.payloads

    # Once the receipt no longer identifies the authorized cursor, it cannot write the lamps.
    previous_owner = c.app.state.physical_play.owner
    receipt["fingerprint"] = "0" * 64
    lease["revision"] += 1
    response = c.post("/hint/show", json=source, headers=headers)
    assert response.status_code == 409
    assert c.app.state.physical_play.revoked == [previous_owner]


def test_strict_box_requires_current_signed_identity_and_local_origin(monkeypatch):
    from katrain.web.core.auth import create_access_token
    from katrain.web.core.box_sso import BoxSSOState, GO_COOKIE_NAME
    from katrain.web.core.config import settings

    monkeypatch.setattr(settings, "KATRAIN_MODE", "board")
    monkeypatch.setattr(settings, "KATRAIN_BOX_SSO", True)
    session = FakeSession("free")
    c = _client(session, authenticated=False)
    box = c.app.state.box_sso = BoxSSOState("/unused")
    box.active_generation = 2
    box.active_user_id = 1
    c.app.state.user_repo = SimpleNamespace(get_user_by_username=lambda username: {"id": 1, "username": username})
    lamps = {
        "channel": str(uuid4()),
        "revision": 1,
        "game_id": "g1",
        "current_node_id": id(session.katrain.game.current_node),
    }
    payload = {"session_id": "s1", "lamps": lamps}
    origin = {"Origin": str(c.base_url).rstrip("/")}
    previous = create_access_token({"sub": "player"}, box_generation=1)
    active = create_access_token({"sub": "player"}, box_generation=2)
    assert c.post("/hint", json=payload, headers={**origin, "Authorization": f"Bearer {active}"}).status_code == 401
    c.cookies.set(GO_COOKIE_NAME, previous)
    assert c.post("/hint", json=payload, headers=origin).status_code == 401
    c.cookies.set(GO_COOKIE_NAME, active)
    assert not c.post("/hint", json=payload, headers={"Origin": "https://other.example"}).json()["physical_lamps"]
    assert c.post("/hint", json=payload, headers=origin).json()["physical_lamps"]
