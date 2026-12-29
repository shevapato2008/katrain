"""HTTP-layer tests for optional vision-service behavior."""

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI
from fastapi.testclient import TestClient

from katrain.web.api.v1.endpoints import vision


def test_status_reports_disabled_when_vision_service_is_not_configured():
    app = FastAPI()
    app.include_router(vision.router, prefix="/vision")

    response = TestClient(app).get("/vision/status")

    assert response.status_code == 200
    assert response.json() == {
        "enabled": False,
        "camera_connected": False,
        "pose_locked": False,
        "sync_state": "idle",
        "bound_session_id": None,
        "camera_ready": False,
        "geometry_ready": False,
        "model_ready": False,
        "recognition_ready": False,
        "led_connected": None,
        "reference_status": "unavailable",
        "reference_reason": None,
        "reference_target_node_id": None,
        "reference_target_revision": None,
        "reference_source_node_id": None,
        "reference_source_revision": None,
    }


@pytest.mark.parametrize("board_connected", [True, False, None])
@pytest.mark.parametrize("has_vision", [False, True])
def test_vision_status_led_uses_board_a_cache_even_without_camera(board_connected, has_vision):
    from types import SimpleNamespace

    app = FastAPI()
    app.include_router(vision.router, prefix="/vision")
    app.state.led = SimpleNamespace(is_connected=lambda: True, is_board_connected=lambda: board_connected)
    if has_vision:
        app.state.vision = SimpleNamespace(
            refresh_status=lambda: None,
            enabled=True,
            camera_status="disconnected",
            pose_lock_status="unlocked",
            sync_state="idle",
            bound_session_id=None,
            _latest_status=SimpleNamespace(
                camera_ready=False, geometry_ready=False, model_ready=False, recognition_ready=False
            ),
        )
    assert TestClient(app).get("/vision/status").json()["led_connected"] is board_connected


class FakeVision:
    def __init__(self):
        self.monitor_calls = []
        self.pause_calls = []
        self.arm_calls = []
        self.expected_boards = []

    def set_monitor(self, active):
        self.monitor_calls.append(active)

    def set_paused(self, paused):
        self.pause_calls.append(paused)

    def set_move_armed(self, armed):
        self.arm_calls.append(armed)

    def set_expected_board(self, board):
        self.expected_boards.append(board)


@pytest.fixture
def client_with_vision():
    app = FastAPI()
    app.include_router(vision.router, prefix="/api/v1/vision")
    fake = FakeVision()
    app.state.vision = fake
    return TestClient(app), fake


class TestMonitorPauseArmExpectedBoard:
    def test_monitor(self, client_with_vision):
        client, fake = client_with_vision
        r = client.post("/api/v1/vision/monitor", json={"active": True})
        assert r.status_code == 200 and fake.monitor_calls == [True]

    def test_pause(self, client_with_vision):
        client, fake = client_with_vision
        r = client.post("/api/v1/vision/pause", json={"paused": True})
        assert r.status_code == 200 and fake.pause_calls == [True]

    def test_move_detection(self, client_with_vision):
        client, fake = client_with_vision
        r = client.post("/api/v1/vision/move-detection", json={"armed": True})
        assert r.status_code == 200 and fake.arm_calls == [True]

    def test_expected_board(self, client_with_vision):
        client, fake = client_with_vision
        board = [[0] * 19 for _ in range(19)]
        board[3][3] = 1
        r = client.post("/api/v1/vision/expected-board", json={"board": board})
        assert r.status_code == 200
        assert fake.expected_boards[-1][3][3] == 1


class TestMonitorStepEndpoint:
    def test_monitor_step_atomic_disarm_expected_rearm_and_setup_fields(self):
        from unittest.mock import MagicMock
        from katrain.vision.config_service import VisionServiceConfig
        from katrain.vision.ipc import CommandType
        from katrain.vision.service import VisionService

        svc = VisionService(VisionServiceConfig())
        svc._worker = MagicMock()
        app = FastAPI()
        app.include_router(vision.router, prefix="/api/v1/vision")
        app.state.vision = svc
        client = TestClient(app)

        board = [[0] * 19 for _ in range(19)]
        board[3][3] = 1
        r = client.post("/api/v1/vision/monitor-step", json={"armed": True, "expected_board": board})
        assert r.status_code == 200 and r.json() == {"ok": True}

        cmds = [call.args[0] for call in svc._worker.send_command.call_args_list]
        assert [c.action for c in cmds] == [
            CommandType.SET_MOVE_ARMED,
            CommandType.SET_EXPECTED_BOARD,
            CommandType.SET_MOVE_ARMED,
        ]
        assert cmds[0].data == {"armed": False}
        assert cmds[1].data["board"] == board
        assert cmds[2].data == {"armed": True}

        svc._worker.send_command.reset_mock()
        setup_board = [[0] * 19 for _ in range(19)]
        setup_board[4][4] = 2
        r2 = client.post(
            "/api/v1/vision/monitor-step",
            json={
                "monitor": True,
                "paused": False,
                "armed": False,
                "setup_target": setup_board,
                "setup_id": "s:entry:1",
            },
        )
        assert r2.status_code == 200 and r2.json() == {"ok": True}
        cmds2 = [call.args[0] for call in svc._worker.send_command.call_args_list]
        assert [c.action for c in cmds2] == [
            CommandType.SET_MONITOR,
            CommandType.SET_PAUSED,
            CommandType.SET_MOVE_ARMED,
            CommandType.ENTER_SETUP_MODE,
        ]
        assert cmds2[0].data == {"active": True}
        assert cmds2[1].data == {"paused": False}
        assert cmds2[2].data == {"armed": False}
        assert cmds2[3].data == {"target_board": setup_board, "setup_id": "s:entry:1"}

    def test_monitor_step_rejects_expected_board_when_bound_with_409(self):
        from unittest.mock import MagicMock
        from katrain.vision.config_service import VisionServiceConfig
        from katrain.vision.service import VisionService

        svc = VisionService(VisionServiceConfig())
        svc._worker = MagicMock()
        svc._bound_session_id = "sess-1"
        app = FastAPI()
        app.include_router(vision.router, prefix="/api/v1/vision")
        app.state.vision = svc

        board = [[0] * 19 for _ in range(19)]
        r = TestClient(app).post("/api/v1/vision/monitor-step", json={"armed": True, "expected_board": board})
        assert r.status_code == 409
        svc._worker.send_command.assert_not_called()

    @pytest.mark.parametrize(
        "payload",
        [
            {"expected_board": [[0]]},
            {"expected_board": [[0] * 19 for _ in range(18)]},
            {"expected_board": [[0] * 18] + [[0] * 19 for _ in range(18)]},
            {"setup_target": [[0] * 19 for _ in range(20)]},
            {"setup_target": []},
        ],
    )
    def test_monitor_step_rejects_non_19x19_boards_with_422(self, payload):
        from unittest.mock import MagicMock
        from katrain.vision.config_service import VisionServiceConfig
        from katrain.vision.service import VisionService

        svc = VisionService(VisionServiceConfig())
        svc._worker = MagicMock()
        app = FastAPI()
        app.include_router(vision.router, prefix="/api/v1/vision")
        app.state.vision = svc

        r = TestClient(app).post("/api/v1/vision/monitor-step", json=payload)
        assert r.status_code == 422
        svc._worker.send_command.assert_not_called()


class _FakeOrch:
    def __init__(self):
        self.resynced = 0

    def resync(self):
        self.resynced += 1


class _FakeVision:
    def __init__(self):
        self.reset_calls = 0

    def reset_sync(self, expected=None):
        self.reset_calls += 1


def _reset_app(with_orch: bool):
    app = FastAPI()
    app.include_router(vision.router, prefix="/vision")
    app.state.vision = _FakeVision()
    if with_orch:
        app.state.physical_play = _FakeOrch()
    return app


def test_sync_reset_drives_orchestrator_resync_when_present():
    app = _reset_app(with_orch=True)
    response = TestClient(app).post("/vision/sync/reset")  # no body -> adopt defaults to "digital"
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert app.state.physical_play.resynced == 1
    # orchestrator owns the reset sequence; the endpoint must not double-drive vision directly
    assert app.state.vision.reset_calls == 0


def test_sync_reset_physical_adopt_bypasses_orchestrator():
    # Ambiguous-stone 忽略 wants physical-adopt: keep the camera board as baseline, NOT the
    # trust-digital resync (which would re-push the digital board and re-detect the stone).
    app = _reset_app(with_orch=True)
    response = TestClient(app).post("/vision/sync/reset", json={"adopt": "physical"})
    assert response.status_code == 200
    assert app.state.physical_play.resynced == 0  # orchestrator bypassed
    assert app.state.vision.reset_calls == 1  # plain physical-adopt reset instead


def test_sync_reset_falls_back_to_vision_without_orchestrator():
    app = _reset_app(with_orch=False)
    response = TestClient(app).post("/vision/sync/reset")
    assert response.status_code == 200
    assert app.state.vision.reset_calls == 1


@pytest.mark.parametrize("setup_id", ["clear-1", "place-2", None])
def test_setup_mode_forwards_optional_identity(setup_id):
    from types import SimpleNamespace
    from unittest.mock import Mock

    app = FastAPI()
    app.include_router(vision.router, prefix="/vision")
    app.state.vision = SimpleNamespace(enter_setup_mode=Mock())
    body = {"target_board": [[0]]}
    if setup_id is not None:
        body["setup_id"] = setup_id
    assert TestClient(app).post("/vision/setup-mode", json=body).status_code == 200
    args, kwargs = app.state.vision.enter_setup_mode.call_args
    assert args[0].tolist() == [[0]]
    assert kwargs == ({"setup_id": setup_id} if setup_id is not None else {})


@pytest.mark.parametrize(
    "body",
    [
        {"session_id": "s"},
        {"game_id": "g"},
        {"session_id": None, "game_id": "g"},
        {"session_id": "s", "game_id": "g", "adopt": "physical"},
    ],
)
def test_scoped_sync_reset_partial_identity_never_falls_back(body):
    app = _reset_app(with_orch=True)
    response = TestClient(app).post("/vision/sync/reset", json=body)
    assert response.status_code in (400, 422)
    assert app.state.physical_play.resynced == app.state.vision.reset_calls == 0


def test_scoped_sync_reset_routes_identity_and_returns_only_recovery_identity():
    from unittest.mock import AsyncMock

    app = _reset_app(with_orch=True)
    result = {"ok": True, "recovery_id": "r", "session_id": "s", "game_id": "g", "current_node_id": 16}
    app.state.physical_play.restore_scoped = AsyncMock(return_value=result)
    response = TestClient(app).post("/vision/sync/reset", json={"adopt": "digital", "session_id": "s", "game_id": "g"})
    assert response.status_code == 200 and response.json() == result
    app.state.physical_play.restore_scoped.assert_awaited_once_with("s", "g")
    assert app.state.physical_play.resynced == app.state.vision.reset_calls == 0


def test_scoped_sync_reset_without_vision_service_is_unavailable():
    app = FastAPI()
    app.include_router(vision.router, prefix="/vision")
    response = TestClient(app).post("/vision/sync/reset", json={"session_id": "s", "game_id": "g"})
    assert response.status_code == 503


@pytest.mark.parametrize("status", ["current", "pending", "limited", "unavailable"])
def test_reference_status_fields_are_exposed_without_changing_readiness(status):
    from types import SimpleNamespace
    from katrain.vision.ipc import WorkerStatus

    app = FastAPI()
    app.include_router(vision.router, prefix="/vision")
    worker_status = WorkerStatus(
        recognition_ready=True,
        reference_status=status,
        reference_reason="test",
        reference_target_node_id=18,
        reference_target_revision=3,
        reference_source_node_id=17,
        reference_source_revision=2,
    )
    app.state.vision = SimpleNamespace(
        refresh_status=lambda: None,
        enabled=True,
        camera_status="connected",
        pose_lock_status="locked",
        sync_state="synced",
        bound_session_id="s",
        _latest_status=worker_status,
    )
    payload = TestClient(app).get("/vision/status").json()
    assert payload["reference_status"] == status
    assert payload["reference_target_node_id"] == 18
    assert payload["reference_source_revision"] == 2
    assert payload["recognition_ready"] is True


def test_detected_board_exposes_camera_frame_metadata():
    from types import SimpleNamespace
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import WorkerStatus
    from katrain.vision.service import VisionService

    board = [[0] * 19 for _ in range(19)]
    board[3][3] = 1
    worker_status = WorkerStatus(
        detected_board=board,
        observation_seq=42,
        camera_stream_generation=3,
        camera_frame_seq=99,
        camera_frame_ts=1234.5,
        frame_usable=True,
    )
    service = VisionService(VisionServiceConfig(enabled=True))
    service._worker = SimpleNamespace(get_status=lambda: worker_status)
    app = FastAPI()
    app.include_router(vision.router, prefix="/api/v1/vision")
    app.state.vision = service

    r = TestClient(app).get("/api/v1/vision/detected-board")
    assert r.status_code == 200
    assert r.json() == {
        "board": board,
        "observation_seq": 42,
        "camera_stream_generation": 3,
        "camera_frame_seq": 99,
        "camera_frame_ts": 1234.5,
        "frame_usable": True,
    }


def _make_review_app(*, caught_up=True, frame_usable=True, board_override=None, is_platform=False):
    import threading
    from types import SimpleNamespace
    from katrain.core.game import BaseGame
    from katrain.core.sgf_parser import Move
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.ipc import WorkerStatus
    from katrain.vision.service import VisionService
    from katrain.web.server import create_app

    app = create_app(enable_engine=False)

    class LocalKatrain:
        def __init__(self):
            self.ai_ladder_commit_lock = threading.RLock()
            self.update_state_callback = None
            self.game_type = "free"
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
            with self.ai_ladder_commit_lock:
                if command == "play":
                    self.game.play(Move(coords=coords, player=self.game.current_node.next_player))
                else:
                    raise AssertionError(command)

    katrain = LocalKatrain()
    session = SimpleNamespace(
        session_id="s1",
        mode="play",
        game_type="free",
        katrain=katrain,
        last_state=katrain.get_state(),
        lock=threading.RLock(),
        user_id=None,
        owner_user_id=None,
        player_b_id=None,
        player_w_id=None,
        touch=lambda: None,
    )
    app.state.session_manager._sessions["s1"] = session

    board = [[0] * 19 for _ in range(19)]
    board[18 - 10][10] = 1
    board[18 - 11][11] = 2
    board[18 - 15][3] = 1  # GTP (3, 15) == vision (row=3, col=3)
    if board_override is not None:
        board = board_override

    status = WorkerStatus(
        detected_board=board,
        observation_seq=15,
        camera_stream_generation=1,
        camera_frame_seq=30,
        camera_frame_ts=55.0,
        frame_usable=frame_usable,
        expected_node_id=id(katrain.game.current_node),
        conflict_id="conf-1",
    )

    class StubWorker:
        def __init__(self):
            self.commands = []

        def send_command(self, cmd):
            self.commands.append(cmd)

        def get_status(self):
            return status

        def poll_events(self):
            return []

    svc = VisionService(VisionServiceConfig(enabled=True))
    svc._worker = StubWorker()
    svc.bind_session("s1", session=session)
    app.state.vision = svc
    app.state.physical_play = SimpleNamespace(board_caught_up=caught_up)
    gateway_calls = []
    if is_platform:
        from unittest.mock import AsyncMock

        gateway = SimpleNamespace(
            is_platform_game=lambda sid: sid == "s1",
            play_move=AsyncMock(
                side_effect=lambda sid, col, row, user_id=0, **kw: gateway_calls.append((col, row, kw))
                or {"status": "ok"}
            ),
        )
        app.state.platform_gateway = gateway
    return app, session, svc, gateway_calls


def test_review_confirm_shares_physical_guard_rejecting_stale_node_uncaught_up_or_missing_stone():
    app, session, svc, _ = _make_review_app()
    node_id = id(session.katrain.game.current_node)
    client = TestClient(app)

    # 1. Stale node rejected
    r_stale = client.post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id + 999,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r_stale.status_code == 409

    # 2. Uncaught up rejected
    app.state.physical_play.board_caught_up = False
    r_uncaught = client.post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r_uncaught.status_code == 409

    # 3. Missing stone rejected
    app.state.physical_play.board_caught_up = True
    svc._worker.get_status().detected_board[3][3] = 0
    r_missing = client.post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r_missing.status_code == 409
    assert session.katrain.game.current_node.depth == 2

    # 4. Valid stone + live node + caught up succeeds
    svc._worker.get_status().detected_board[3][3] = 1
    r_ok = client.post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert session.katrain.game.current_node.depth == 3
    assert session.katrain.game.current_node.move.coords == (3, 15)


def test_review_confirm_routes_platform_games_through_gateway_with_expected_guards():
    app, session, svc, gateway_calls = _make_review_app(is_platform=True)
    node_id = id(session.katrain.game.current_node)
    r = TestClient(app).post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r.status_code == 200, r.text
    assert gateway_calls == [(3, 15, {"expected_node_id": node_id, "expected_color": "B"})]


def test_review_resample_calls_vision_resample_conflict():
    from katrain.vision.ipc import CommandType

    app, session, svc, _ = _make_review_app()
    svc._worker.commands.clear()
    r = TestClient(app).post("/api/v1/vision/review/resample", json={"session_id": "s1"})
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    assert any(cmd.action == CommandType.RESAMPLE_CONFLICT for cmd in svc._worker.commands)


def test_api_move_with_vision_source_shares_physical_guard():
    app, session, svc, _ = _make_review_app()
    node_id = id(session.katrain.game.current_node)
    svc._worker.get_status().detected_board[3][3] = 0  # missing on board
    r = TestClient(app).post(
        "/api/move",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_ambiguous",
        },
    )
    assert r.status_code == 409
    assert session.katrain.game.current_node.depth == 2


def test_review_confirm_refreshes_stale_conflict_id_before_validation():
    from katrain.vision.ipc import WorkerStatus

    app, session, svc, _ = _make_review_app()
    node_id = id(session.katrain.game.current_node)
    stale = WorkerStatus(
        detected_board=svc._worker.get_status().detected_board,
        observation_seq=15,
        frame_usable=True,
        expected_node_id=node_id,
        conflict_id="old-cid",
    )
    live = WorkerStatus(
        detected_board=svc._worker.get_status().detected_board,
        observation_seq=16,
        frame_usable=True,
        expected_node_id=node_id,
        conflict_id="live-cid",
    )
    svc._latest_status = stale
    svc._worker.get_status = lambda: live

    client = TestClient(app)
    r_wrong = client.post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "wrong-cid",
        },
    )
    assert r_wrong.status_code == 409
    assert "Conflict" in r_wrong.json()["detail"]

    svc._latest_status = stale
    r_ok = client.post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "live-cid",
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert svc._latest_status.conflict_id == "live-cid"


def test_review_confirm_refreshes_conflict_id_via_refresh_status_on_observation_path():
    from katrain.vision.ipc import WorkerStatus

    app, session, svc, _ = _make_review_app()
    node_id = id(session.katrain.game.current_node)
    board = svc._worker.get_status().detected_board
    stale = WorkerStatus(detected_board=board, observation_seq=15, frame_usable=True, conflict_id="old-cid")
    live = WorkerStatus(detected_board=board, observation_seq=16, frame_usable=True, conflict_id="live-cid")
    svc._latest_status = stale
    svc.get_board_observation = lambda: (board, 16)
    svc.refresh_status = lambda: setattr(svc, "_latest_status", live)

    r_wrong = TestClient(app).post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "old-cid",
        },
    )
    assert r_wrong.status_code == 409

    svc._latest_status = stale
    r_ok = TestClient(app).post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "live-cid",
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert svc._latest_status.conflict_id == "live-cid"


@pytest.mark.parametrize("has_orchestrator", [True, False])
@pytest.mark.parametrize("outcome", ["ok", "game_ended"])
def test_review_confirm_platform_game_flushes_orchestrator_or_vision_before_returning(has_orchestrator, outcome):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from katrain.vision.ipc import CommandType
    from katrain.web.platforms.gateway import PlatformMoveRejectedError

    app, session, svc, _ = _make_review_app(is_platform=True)
    node_id = id(session.katrain.game.current_node)
    if outcome == "game_ended":
        app.state.platform_gateway.play_move = AsyncMock(
            side_effect=PlatformMoveRejectedError("ended", reason="game_ended")
        )
    if has_orchestrator:
        binding_source = object()
        orch = SimpleNamespace(
            board_caught_up=True,
            binding_source=binding_source,
            on_game_state=MagicMock(),
        )
        app.state.physical_play = orch
    else:
        orch = None
        app.state.physical_play = None
    svc._worker.commands.clear()

    r = TestClient(app).post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r.status_code == 200, r.text
    if has_orchestrator:
        orch.on_game_state.assert_called_once_with(None, source=orch.binding_source)
    else:
        actions = [cmd.action for cmd in svc._worker.commands]
        assert CommandType.SET_EXPECTED_BOARD in actions
        assert CommandType.RESAMPLE_CONFLICT in actions


def test_api_move_non_vision_source_with_expected_node_id_skips_physical_stone_check():
    app, session, svc, gateway_calls = _make_review_app(is_platform=True)
    node_id = id(session.katrain.game.current_node)
    svc._worker.get_status().detected_board[3][3] = 0  # not on physical camera board
    client = TestClient(app)

    r_stale = client.post(
        "/api/move",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id + 999,
            "expected_color": "B",
            "source": "screen",
        },
    )
    assert r_stale.status_code == 409
    assert gateway_calls == []

    r_ok = client.post(
        "/api/move",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "screen",
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert gateway_calls == [(3, 15, {"expected_node_id": node_id, "expected_color": "B"})]


def test_review_confirm_local_noop_play_returns_409():
    app, session, svc, _ = _make_review_app()
    node_id = id(session.katrain.game.current_node)

    class NoOpKatrain(type(session.katrain)):
        def __call__(self, command, coords=None, **kwargs):
            return None

    session.katrain.__class__ = NoOpKatrain
    r = TestClient(app).post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r.status_code == 409
    assert r.json()["detail"] == "Move was not applied"


@pytest.mark.parametrize("orch_mode", ["unbound", "other_session", "bound_game_ended"])
def test_review_confirm_flush_handles_unbound_or_other_orchestrator_and_game_ended(orch_mode):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from katrain.vision.ipc import CommandType
    from katrain.web.platforms.gateway import PlatformMoveRejectedError

    app, session, svc, _ = _make_review_app(is_platform=True)
    node_id = id(session.katrain.game.current_node)
    if orch_mode == "unbound":
        orch = SimpleNamespace(board_caught_up=True, binding_source=None, on_game_state=MagicMock())
    elif orch_mode == "other_session":
        orch = SimpleNamespace(
            board_caught_up=True,
            _session_id="other",
            binding_source=SimpleNamespace(session_id="other"),
            on_game_state=MagicMock(),
        )
    else:
        app.state.platform_gateway.play_move = AsyncMock(
            side_effect=PlatformMoveRejectedError("ended", reason="game_ended")
        )
        orch = SimpleNamespace(
            board_caught_up=True,
            _session_id="s1",
            binding_source=SimpleNamespace(session_id="s1"),
            on_game_state=MagicMock(),
        )
    app.state.physical_play = orch
    svc._worker.commands.clear()

    r = TestClient(app).post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r.status_code == 200, r.text
    actions = [cmd.action for cmd in svc._worker.commands]
    if orch_mode == "bound_game_ended":
        orch.on_game_state.assert_called_once_with(None, source=orch.binding_source)
        assert CommandType.RESAMPLE_CONFLICT in actions
    else:
        orch.on_game_state.assert_not_called()
        assert CommandType.SET_EXPECTED_BOARD in actions
        assert CommandType.RESAMPLE_CONFLICT in actions


def test_review_confirm_free_ai_mode_disallows_opposite_extra():
    from types import SimpleNamespace
    from katrain.core.constants import PLAYER_AI, PLAYER_HUMAN

    app, session, svc, _ = _make_review_app()
    session.katrain.players_info = {
        "B": SimpleNamespace(human=True, ai=False, player_type=PLAYER_HUMAN),
        "W": SimpleNamespace(human=False, ai=True, player_type=PLAYER_AI),
    }
    node_id = id(session.katrain.game.current_node)
    # Place an unexpected White stone on the board alongside the Black move being reviewed
    svc._worker.get_status().detected_board[4][4] = 2

    r = TestClient(app).post(
        "/api/v1/vision/review/confirm",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "expected_node_id": node_id,
            "expected_color": "B",
            "source": "vision_conflict_select",
            "conflict_id": "conf-1",
        },
    )
    assert r.status_code == 409
    assert "extra_unrelated" in r.json()["detail"]
    assert session.katrain.game.current_node.depth == 2


def test_local_confirm_pass_without_orchestrator_publishes_next_expected_player():
    from katrain.vision.ipc import CommandType
    from katrain.web.core.local_confirmation import local_confirmation_for

    app, session, svc, _ = _make_review_app()
    session.game_type = "pvp_local"
    session.katrain.game_type = "pvp_local"
    session.katrain.game.terminal = False
    session.katrain.local_geometry_paused = False
    session.katrain.local_confirmation_in_progress = False
    session.katrain.local_confirmation_state = {"status": "idle", "reason": None, "points": []}
    session.katrain.clock_exhausted = lambda: False
    session.katrain.start_clock = lambda: True
    session.katrain.update_timer = lambda: None
    session.katrain.update_state = lambda: None
    app.state.physical_play = None  # No orchestrator

    # Re-bind as pvp_local and publish initial expected_player="B"
    svc.bind_session("s1", session=session)
    source = svc.capture_binding_source("s1", session)
    svc.publish_expected_from_stones(
        source,
        session.katrain.get_state()["stones"],
        expected_node_id=id(session.katrain.game.current_node),
        expected_player="B",
    )
    svc._worker.commands.clear()

    local_confirmation_for(session).ready(session.katrain.game.game_id, "screen", svc)
    node_before = id(session.katrain.game.current_node)

    r = TestClient(app).post(
        "/api/local/confirm",
        json={
            "session_id": "s1",
            "expected_game_id": session.katrain.game.game_id,
            "expected_node_id": node_before,
            "color": "B",
            "request_id": "pass-req-1",
            "input": "screen",
            "action": "pass",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["accepted"] is True

    set_cmds = [c for c in svc._worker.commands if c.action == CommandType.SET_EXPECTED_BOARD]
    assert set_cmds, "Expected SET_EXPECTED_BOARD after pass in pvp_local without orchestrator"
    assert set_cmds[-1].data["expected_player"] == "W"
    assert set_cmds[-1].data["expected_node_id"] == id(session.katrain.game.current_node)


def test_api_move_vision_source_omitting_expected_node_and_color_pins_validated_node_against_race():
    from katrain.core.sgf_parser import Move
    from katrain.web import server as web_server

    # 1) Local session race: board advances between _validate_physical_submission and local commit lock
    app, session, svc, _ = _make_review_app()
    orig_validate = web_server._validate_physical_submission

    def racing_validate(*args, **kwargs):
        res = orig_validate(*args, **kwargs)
        assert res.ok
        # Simulate another move committing concurrently right after guard validation
        session.katrain.game.play(Move(coords=(15, 3), player="B"))
        return res

    web_server._validate_physical_submission = racing_validate
    try:
        r = TestClient(app).post(
            "/api/move",
            json={
                "session_id": "s1",
                "coords": [3, 15],
                "source": "vision_confirm",
                # Intentionally omit expected_node_id and expected_color
            },
        )
    finally:
        web_server._validate_physical_submission = orig_validate

    assert r.status_code == 409, r.text
    assert "stale" in r.json()["detail"].lower() or "turn" in r.json()["detail"].lower()
    assert session.katrain.game.current_node.depth == 3  # Only the racing move, NOT the stale vision move

    # 2) Platform/gateway session: pinned expected_node_id and expected_color forwarded to gateway
    app_p, session_p, svc_p, gateway_calls = _make_review_app(is_platform=True)
    node_id = id(session_p.katrain.game.current_node)
    r_p = TestClient(app_p).post(
        "/api/move",
        json={
            "session_id": "s1",
            "coords": [3, 15],
            "source": "vision_confirm",
            # Intentionally omit expected_node_id and expected_color
        },
    )
    assert r_p.status_code == 200, r_p.text
    assert gateway_calls == [(3, 15, {"expected_node_id": node_id, "expected_color": "B"})]


def test_is_two_human_local_session_dict_fallback_rejects_synthetic_ai_or_non_human():
    from types import SimpleNamespace
    from katrain.web.server import _is_two_human_local_session

    def _sess(players_info):
        return SimpleNamespace(
            game_type="free",
            player_b_id=None,
            player_w_id=None,
            last_state={"players_info": players_info},
            katrain=SimpleNamespace(game_type="free", platform_engine_color=None, players_info=players_info),
        )

    # Real WebKaTrain.get_state() dicts (only have player_type) remain accepted
    assert _is_two_human_local_session(
        _sess({"B": {"player_type": "player:human"}, "W": {"player_type": "player:human"}}),
        fail_closed=False,
    )
    # Synthetic dict with ai=True is rejected
    assert not _is_two_human_local_session(
        _sess({"B": {"player_type": "player:human"}, "W": {"player_type": "player:human", "ai": True}}),
        fail_closed=False,
    )
    # Synthetic dict with human=False is rejected
    assert not _is_two_human_local_session(
        _sess({"B": {"player_type": "player:human", "human": False}, "W": {"player_type": "player:human"}}),
        fail_closed=False,
    )
