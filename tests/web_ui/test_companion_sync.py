"""Tests for Task 2: commit-lock seq, 409 sync, slow WS isolation, multi-listener BoxSSO, companion-session, and report events."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from jose import jwt
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# tests/web_ui/conftest.py replaces katrain.web.interface with a MagicMock;
# pop it so this suite exercises the real WebKaTrain commit lock & state_seq.
sys.modules.pop("katrain.web.interface", None)

from katrain.core.constants import PLAYER_HUMAN  # noqa: E402
from katrain.web.api.v1.endpoints.auth import get_current_user, get_current_user_optional, require_writable_user  # noqa: E402
from katrain.web.core import models_db  # noqa: E402
from katrain.web.core.auth import SQLAlchemyUserRepository  # noqa: E402
from katrain.web.core.box_sso import BoxSSOState  # noqa: E402
from katrain.web.core.config import settings  # noqa: E402
from katrain.web.core.models_db import TsumegoProblem  # noqa: E402
from katrain.web.interface import WebKaTrain  # noqa: E402
from katrain.web.models import User  # noqa: E402
from katrain.web.server import create_app  # noqa: E402
from katrain.web.session import LobbyManager, Matchmaker, SessionManager, WebSession  # noqa: E402


@asynccontextmanager
async def _no_lifespan(app):
    yield


def _attach_real_session(app, *, user_id: int = 10, username: str = "owner") -> tuple[str, str, int]:
    manager = app.state.session_manager
    runtime = WebKaTrain(force_package_config=True, enable_engine=False)
    runtime.save_config = lambda *_args, **_kwargs: None
    runtime.start(skip_initial_analysis=True)
    for color in ("B", "W"):
        runtime.players_info[color].update(player_type=PLAYER_HUMAN)
    runtime.account_user_id = user_id
    runtime.deliver_analysis = True

    session = WebSession(session_id="companion-s1", katrain=runtime, user_id=user_id)
    manager._sessions[session.session_id] = session
    runtime.update_state_callback = lambda state, sid=session.session_id: manager._on_state(sid, state)
    runtime.message_callback = lambda msg_type, data, sid=session.session_id: manager._on_message(sid, msg_type, data)
    state = runtime.get_state()
    session.last_state = state
    return session.session_id, state["game_id"], state["seq"]


@pytest.fixture
def companion_sync_app(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "KATRAIN_MODE", "server")
    monkeypatch.setattr(settings, "KATRAIN_BOX_SSO", False)
    app = create_app(enable_engine=False)
    app.router.lifespan_context = _no_lifespan

    engine = create_engine(f"sqlite:///{tmp_path / 'companion_sync.db'}", connect_args={"check_same_thread": False})
    models_db.Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    db = SessionLocal()
    user = models_db.User(id=10, username="owner", hashed_password="fake")
    db.add(user)
    db.add(
        TsumegoProblem(
            id="p1",
            level="15K",
            category="life-death",
            hint="black to live",
            board_size=19,
            initial_black=[],
            initial_white=[],
            sgf_content="(;GM[1]FF[4]SZ[19])",
        )
    )
    db.commit()
    db.close()

    def override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    from katrain.web.core.db import get_db

    test_user = User(id=10, username="owner")
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: test_user
    app.dependency_overrides[get_current_user_optional] = lambda: test_user
    app.dependency_overrides[require_writable_user] = lambda: test_user
    app.state.user_repo = SQLAlchemyUserRepository(SessionLocal)
    app.state.user_game_repo = MagicMock()
    app.state.user_game_analysis_repo = MagicMock()
    app.state.growth_activity_repo = MagicMock()
    app.state.repository_dispatcher = None

    events: list[tuple[str, dict]] = []
    app.state.companion_event_dispatcher = lambda path, payload: events.append((path, payload))
    app.state._captured_events = events

    yield app
    engine.dispose()


def test_move_uses_coords_increments_commit_seq_and_rejects_stale_409(companion_sync_app):
    app = companion_sync_app
    sid, gid, seq0 = _attach_real_session(app)
    client = TestClient(app)

    # KataGo analysis update MUST NOT increment seq
    session = app.state.session_manager.get_session(sid)
    session.katrain.game.current_node.set_analysis(
        {"rootInfo": {"winrate": 0.55, "scoreLead": 0.8, "visits": 50}, "moveInfos": []}
    )
    session.katrain.update_state(_force=True)
    state_after_analysis = client.get(f"/api/state?session_id={sid}").json()["state"]
    assert state_after_analysis["seq"] == seq0

    # Valid move with matching X-Expected-Game-Id & X-Expected-Seq
    r1 = client.post(
        "/api/move",
        json={"session_id": sid, "coords": [3, 3]},
        headers={
            "X-Companion-Client-Id": "ipad-1",
            "X-Expected-Game-Id": gid,
            "X-Expected-Seq": str(seq0),
        },
    )
    assert r1.status_code == 200
    assert r1.json()["state"]["seq"] == seq0 + 1
    assert r1.json()["state"]["origin_client_id"] == "ipad-1"

    # Stale move with old seq0 -> 409 Conflict with seq_conflict payload
    r2 = client.post(
        "/api/move",
        json={"session_id": sid, "coords": [15, 15]},
        headers={
            "X-Companion-Client-Id": "box-1",
            "X-Expected-Game-Id": gid,
            "X-Expected-Seq": str(seq0),
        },
    )
    assert r2.status_code == 409
    body = r2.json()
    assert body["detail"] == "seq_conflict"
    assert body["current_game_id"] == gid
    assert body["current_seq"] == seq0 + 1
    assert body["state"]["seq"] == seq0 + 1

    # Undo/redo/new-game also increment seq and enforce expected headers
    r3 = client.post(
        "/api/undo",
        json={"session_id": sid, "n_times": 1},
        headers={
            "X-Companion-Client-Id": "ipad-1",
            "X-Expected-Game-Id": gid,
            "X-Expected-Seq": str(seq0 + 1),
        },
    )
    assert r3.status_code == 200
    assert r3.json()["state"]["seq"] == seq0 + 2
    assert r3.json()["state"]["origin_client_id"] == "ipad-1"

    # Wrong game_id -> 409
    r4 = client.post(
        "/api/redo",
        json={"session_id": sid, "n_times": 1},
        headers={"X-Expected-Game-Id": "wrong-gid", "X-Expected-Seq": str(seq0 + 2)},
    )
    assert r4.status_code == 409
    assert r4.json()["detail"] == "seq_conflict"


@pytest.mark.asyncio
async def test_box_sso_preserves_pvp_callback_and_notifies_companion(tmp_path):
    key_path = tmp_path / "bridge.key"
    key_path.write_text("bridge-secret\n", encoding="utf-8")
    box_sso = BoxSSOState(str(key_path))

    pvp_called: list[int] = []
    companion_called: list[int] = []

    async def pvp_cb(gen: int):
        pvp_called.append(gen)

    async def comp_cb(gen: int):
        companion_called.append(gen)

    async def broken_cb(gen: int):
        raise RuntimeError("8095 offline")

    box_sso.on_revoke_generation = pvp_cb
    box_sso.add_revoke_listener(broken_cb)
    box_sso.add_revoke_listener(comp_cb)

    await box_sso.activate(1, user_id=10)
    await box_sso.activate(2, user_id=11)
    assert pvp_called == [1]
    assert companion_called == [1]

    assert await box_sso.clear(2) is True
    assert pvp_called == [1, 2]
    assert companion_called == [1, 2]


@pytest.mark.asyncio
async def test_companion_session_endpoint_auth_and_fail_closed(tmp_path, monkeypatch):
    sso_key_path = tmp_path / "box-sso-bridge.key"
    sso_key_path.write_text("sso-bridge-secret\n", encoding="utf-8")
    comp_key_path = tmp_path / "companion-bridge.key"
    comp_key_path.write_text("companion-bridge-secret\n", encoding="utf-8")

    monkeypatch.setattr(settings, "KATRAIN_BOX_SSO", True)
    monkeypatch.setattr(settings, "KATRAIN_BOX_SSO_BRIDGE_KEY_PATH", str(sso_key_path))
    monkeypatch.setattr(settings, "KATRAIN_IDENTITY_GO_SOCKET", "")
    monkeypatch.setenv("SMARTBOX_COMPANION_BRIDGE_KEY_PATH", str(comp_key_path))

    monkeypatch.setattr(settings, "KATRAIN_MODE", "server")
    app = create_app(enable_engine=False)
    monkeypatch.setattr(settings, "KATRAIN_MODE", "board")
    app.router.lifespan_context = _no_lifespan

    engine = create_engine(f"sqlite:///{tmp_path / 'sso.db'}", connect_args={"check_same_thread": False})
    models_db.Base.metadata.create_all(bind=engine)
    app.state.user_repo = SQLAlchemyUserRepository(sessionmaker(bind=engine))
    app.state.remote_client = MagicMock()
    app.state.remote_client.set_tokens = MagicMock()
    app.state.remote_client.clear_tokens = MagicMock()
    app.state.lobby_manager = LobbyManager()
    app.state.matchmaker = Matchmaker()
    app.state.session_manager = SessionManager(enable_engine=False)
    app.state.game_repo = None

    try:
        # Non-loopback rejected with 403
        async with AsyncClient(
            transport=ASGITransport(app=app, client=("198.51.100.10", 4242)),
            base_url="http://127.0.0.1:8081",
        ) as remote_client:
            r_remote = await remote_client.post(
                "/api/v1/auth/box-sso/companion-session",
                headers={"X-Companion-Bridge-Key": "companion-bridge-secret"},
            )
            assert r_remote.status_code == 403

        async with AsyncClient(
            transport=ASGITransport(app=app, client=("127.0.0.1", 50000)),
            base_url="http://127.0.0.1:8081",
        ) as client:
            # Missing / wrong bridge key -> 403
            r_bad_key = await client.post(
                "/api/v1/auth/box-sso/companion-session",
                headers={"X-Companion-Bridge-Key": "wrong-key"},
            )
            assert r_bad_key.status_code == 403

            # No active box session -> 409
            r_no_session = await client.post(
                "/api/v1/auth/box-sso/companion-session",
                headers={"X-Companion-Bridge-Key": "companion-bridge-secret"},
            )
            assert r_no_session.status_code == 409

            # Bootstrap real user generation=7
            boot = await client.post(
                "/api/v1/auth/box-sso/bootstrap",
                headers={"X-SmartBox-Bridge-Key": "sso-bridge-secret"},
                json={
                    "username": "alice",
                    "generation": 7,
                    "remote_access_token": "r-acc",
                    "remote_refresh_token": "r-ref",
                },
            )
            assert boot.status_code == 200
            app.state.remote_client.set_tokens.reset_mock()

            # Mint companion-session using X-Companion-Bridge-Key
            res = await client.post(
                "/api/v1/auth/box-sso/companion-session",
                headers={"X-Companion-Bridge-Key": "companion-bridge-secret"},
            )
            assert res.status_code == 200
            data = res.json()
            assert data["generation"] == 7
            assert data["is_guest"] is False
            assert app.state.box_sso.active_generation == 7
            app.state.remote_client.set_tokens.assert_not_called()

            claims = jwt.decode(data["sb_go_token"], settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
            assert claims["sub"] == "alice"
            assert claims["box_generation"] == 7
            assert claims["is_guest"] is False

            # Also accepts X-SmartBox-Bridge-Key
            res_smartbox = await client.post(
                "/api/v1/auth/box-sso/companion-session",
                headers={"X-SmartBox-Bridge-Key": "sso-bridge-secret"},
            )
            assert res_smartbox.status_code == 200

            # Guest bootstrap -> is_guest=True
            gboot = await client.post(
                "/api/v1/auth/box-sso/guest-bootstrap",
                headers={"X-SmartBox-Bridge-Key": "sso-bridge-secret"},
                json={"generation": 8},
            )
            assert gboot.status_code == 200
            gres = await client.post(
                "/api/v1/auth/box-sso/companion-session",
                headers={"X-Companion-Bridge-Key": "companion-bridge-secret"},
            )
            assert gres.status_code == 200
            assert gres.json()["generation"] == 8
            assert gres.json()["is_guest"] is True

            # KATRAIN_IDENTITY_GO_SOCKET enabled -> explicit fail-closed 503
            monkeypatch.setattr(settings, "KATRAIN_IDENTITY_GO_SOCKET", "/run/smartbox/identity-go.sock")
            r_503 = await client.post(
                "/api/v1/auth/box-sso/companion-session",
                headers={"X-Companion-Bridge-Key": "companion-bridge-secret"},
            )
            assert r_503.status_code == 503
    finally:
        engine.dispose()


def test_finish_ended_game_and_tsumego_emit_report_events(companion_sync_app):
    app = companion_sync_app
    sid, _gid, _seq0 = _attach_real_session(app)
    client = TestClient(app)

    r_resign = client.post("/api/resign", json={"session_id": sid})
    assert r_resign.status_code == 200
    events = app.state._captured_events
    assert any(path == "/api/internal/report-event" and payload["kind"] == "game_finished" for path, payload in events)

    r_tsumego = client.post(
        "/api/v1/tsumego/progress/p1",
        json={"completed": True, "attempts": 1, "lastDuration": 12},
    )
    assert r_tsumego.status_code == 200
    assert any(
        path == "/api/internal/report-event"
        and payload["kind"] == "tsumego_completed"
        and payload["problem_id"] == "p1"
        for path, payload in events
    )


@pytest.mark.asyncio
async def test_slow_ws_client_dropped_after_timeout():
    manager = SessionManager(enable_engine=False)
    runtime = MagicMock()
    session = WebSession(session_id="ws-slow", katrain=runtime, user_id=10)

    class FastWS:
        def __init__(self):
            self.sent = []

        async def send_json(self, payload):
            self.sent.append(payload)

    class StalledWS:
        async def send_json(self, payload):
            await asyncio.sleep(5.0)

    fast_ws = FastWS()
    stalled_ws = StalledWS()
    session.sockets.add(fast_ws)
    session.sockets.add(stalled_ws)

    await asyncio.wait_for(
        manager._broadcast_payload(session, {"type": "game_update", "state": {"seq": 2}}),
        timeout=1.5,
    )
    assert len(fast_ws.sent) == 1
    assert fast_ws in session.sockets
    assert stalled_ws not in session.sockets


def test_other_mutation_endpoints_increment_seq_and_reject_stale(companion_sync_app):
    app = companion_sync_app
    sid, gid, seq0 = _attach_real_session(app)
    client = TestClient(app)

    # /api/edit-game
    r_edit = client.post(
        "/api/edit-game",
        json={"session_id": sid, "komi": 7.5},
        headers={"X-Companion-Client-Id": "ipad-2", "X-Expected-Game-Id": gid, "X-Expected-Seq": str(seq0)},
    )
    assert r_edit.status_code == 200
    assert r_edit.json()["state"]["seq"] == seq0 + 1
    assert r_edit.json()["state"]["origin_client_id"] == "ipad-2"

    # /api/new-game changes game_id and increments seq
    r_new = client.post(
        "/api/new-game",
        json={"session_id": sid, "size": 19, "komi": 6.5},
        headers={"X-Companion-Client-Id": "ipad-2", "X-Expected-Game-Id": gid, "X-Expected-Seq": str(seq0 + 1)},
    )
    assert r_new.status_code == 200
    gid2 = r_new.json()["state"]["game_id"]
    seq2 = r_new.json()["state"]["seq"]
    assert gid2 != gid
    assert seq2 == seq0 + 2

    # Stale old game_id -> 409
    r_stale = client.post(
        "/api/move",
        json={"session_id": sid, "coords": [3, 3]},
        headers={"X-Expected-Game-Id": gid, "X-Expected-Seq": str(seq2)},
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["current_game_id"] == gid2

    # /api/sgf/load
    r_sgf = client.post(
        "/api/sgf/load",
        json={"session_id": sid, "sgf": "(;GM[1]FF[4]SZ[19];B[pd];W[dd])", "skip_analysis": True},
        headers={"X-Companion-Client-Id": "box-2", "X-Expected-Game-Id": gid2, "X-Expected-Seq": str(seq2)},
    )
    assert r_sgf.status_code == 200
    gid3 = r_sgf.json()["state"]["game_id"]
    seq3 = r_sgf.json()["state"]["seq"]
    assert seq3 == seq2 + 1
    assert r_sgf.json()["state"]["origin_client_id"] == "box-2"

    # /api/nav (enter research mode to navigate freely)
    session = app.state.session_manager.get_session(sid)
    session.mode = "research"
    target_node = session.katrain.game.root.children[0]
    r_nav = client.post(
        "/api/nav",
        json={"session_id": sid, "node_id": id(target_node)},
        headers={"X-Companion-Client-Id": "ipad-3", "X-Expected-Game-Id": gid3, "X-Expected-Seq": str(seq3)},
    )
    assert r_nav.status_code == 200
    assert r_nav.json()["state"]["seq"] == seq3 + 1
    assert r_nav.json()["state"]["origin_client_id"] == "ipad-3"


@pytest.mark.asyncio
async def test_post_companion_internal_best_effort_and_sends_bridge_key(tmp_path, monkeypatch):
    from katrain.web.core.box_sso import post_companion_internal

    key_path = tmp_path / "companion-bridge.key"
    key_path.write_text("comp-key-123\n", encoding="utf-8")
    monkeypatch.setenv("SMARTBOX_COMPANION_BRIDGE_KEY_PATH", str(key_path))
    monkeypatch.setenv("SMARTBOX_COMPANION_INTERNAL_URL", "http://127.0.0.1:1")

    # Unreachable loopback port returns False cleanly without raising
    ok = await post_companion_internal("/api/internal/report-event", {"kind": "game_finished"}, timeout=0.2)
    assert ok is False

    # Verify header & JSON payload via mocked httpx.AsyncClient
    captured = {}

    class FakeAsyncClient:
        def __init__(self, *, timeout, **kwargs):
            captured["timeout"] = timeout
            captured["trust_env"] = kwargs.get("trust_env")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, *, json, headers):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return httpx.Response(200, json={"ok": True})

    monkeypatch.setenv("SMARTBOX_COMPANION_INTERNAL_URL", "http://127.0.0.1:8095")
    monkeypatch.setattr("katrain.web.core.box_sso.httpx.AsyncClient", FakeAsyncClient)

    ok2 = await post_companion_internal("/api/internal/report-event", {"kind": "tsumego_completed", "problem_id": "p1"})
    assert ok2 is True, f"captured={captured}"
    assert captured["timeout"] == 1.0
    assert captured["trust_env"] is False
    assert captured["url"] == "http://127.0.0.1:8095/api/internal/report-event"
    assert captured["headers"]["X-Companion-Bridge-Key"] == "comp-key-123"
    assert captured["json"]["kind"] == "tsumego_completed"
