"""Track 1 regression tests: SQLite WAL/pragmas and event-loop DB offloading."""

from __future__ import annotations

import asyncio
import importlib.util
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from jose import jwt
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from katrain.web.api.v1.endpoints.auth import get_user_from_token
from katrain.web.core import models_db
from katrain.web.core.baipu_history import BaipuHistoryRepository
from katrain.web.core.baipu_history_sync import BaipuHistoryService
from katrain.web.core.config import settings
from katrain.web.core.db import enable_sqlite_foreign_keys, is_thread_isolated_sqlite, run_sync_db
from katrain.web.core.ledger_immutability import install as install_ledger_immutability_triggers
from katrain.web.core.repository import RepositoryDispatcher, enqueue_sync_item
from katrain.web.core.sync_worker import SyncWorker

SGF = "(;GM[1]FF[4]SZ[19];B[aa];W[bb];B[cc])"
OPEN = {"sgf_content": SGF, "source_id": "kifu_1", "name": "Example"}


def test_file_backed_sqlite_enables_wal_normal_sync_and_busy_timeout(tmp_path):
    db_path = tmp_path / "wal_check.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    try:
        enable_sqlite_foreign_keys(engine)
        models_db.Base.metadata.create_all(engine)
        install_ledger_immutability_triggers(engine)
        with engine.connect() as conn:
            fk = conn.execute(text("PRAGMA foreign_keys")).scalar_one()
            journal = str(conn.execute(text("PRAGMA journal_mode")).scalar_one()).lower()
            sync_mode = int(conn.execute(text("PRAGMA synchronous")).scalar_one())
            busy = int(conn.execute(text("PRAGMA busy_timeout")).scalar_one())
            temp_store = int(conn.execute(text("PRAGMA temp_store")).scalar_one())

        assert fk == 1
        assert journal == "wal"
        assert sync_mode == 1  # NORMAL
        assert busy >= 5000
        assert temp_store == 2  # MEMORY

        # Immutability triggers remain intact under WAL mode.
        with engine.begin() as conn:
            conn.execute(models_db.User.__table__.insert().values(id=1, username="u1", hashed_password="x"))
            conn.execute(
                models_db.AiLadderGameLedger.__table__.insert().values(
                    user_id=1,
                    game_id="g-wal-1",
                    user_color="B",
                    game_type="ai_ladder_ranked",
                    opponent_rung=5,
                    result="win",
                    counted=False,
                    reason="uncounted_test",
                )
            )
        with pytest.raises(Exception):
            with engine.begin() as conn:
                conn.execute(text("UPDATE ai_ladder_game_ledger SET result = 'W+R' WHERE game_id = 'g-wal-1'"))
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_baipu_history_service_offloads_blocking_repo_calls():
    loop_thread = threading.get_ident()
    observed_threads: list[int] = []

    class SlowRepo:
        def open(self, user_id, data, board=False):
            observed_threads.append(threading.get_ident())
            time.sleep(0.12)
            return {
                "id": "a" * 64,
                "user_id": user_id,
                "source_id": "k1",
                "name": "Ex",
                "sgf_content": SGF,
                "sgf_sha256": "a" * 64,
                "replay_version": 1,
                "total": 3,
                "k": 0,
                "writer_id": "w",
                "local_revision": 0,
                "base_revision": None,
                "sync_state": "local",
                "updated_at": "2026-01-01T00:00:00Z",
                "last_error": None,
                "conflict_remote": None,
            }

        def save(self, user_id, record_id, data, board=False):
            observed_threads.append(threading.get_ident())
            time.sleep(0.12)
            return {**self.open(user_id, {}, board=board), "k": data["k"]}

    service = BaipuHistoryService(SlowRepo(), remote_client=None, connectivity=None)

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.02)

    tick_task = asyncio.create_task(ticker())
    try:
        row = await service.open(1, OPEN)
        saved = await service.save(1, "a" * 64, {"k": 1, "expected_local_revision": 0, "writer_id": "w"})
    finally:
        tick_task.cancel()
        await asyncio.gather(tick_task, return_exceptions=True)

    assert row["k"] == 0
    assert saved["k"] == 1
    assert all(tid != loop_thread for tid in observed_threads)
    assert ticks >= 6


@pytest.mark.asyncio
async def test_get_user_from_token_offloads_blocking_repo_lookup():
    loop_thread = threading.get_ident()
    called_threads: list[int] = []

    class SlowUserRepo:
        def get_user_by_username(self, username: str):
            called_threads.append(threading.get_ident())
            time.sleep(0.10)
            return {
                "id": 7,
                "username": username,
                "email": None,
                "is_admin": False,
                "is_guest": False,
                "chips": 0,
                "total_games": 0,
                "total_wins": 0,
                "created_at": "2026-01-01T00:00:00Z",
            }

    token = jwt.encode({"sub": "alice", "type": "access"}, settings.SECRET_KEY, algorithm=settings.ALGORITHM)
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.02)

    tick_task = asyncio.create_task(ticker())
    try:
        user = await get_user_from_token(token, SlowUserRepo())
    finally:
        tick_task.cancel()
        await asyncio.gather(tick_task, return_exceptions=True)

    assert user.username == "alice"
    assert called_threads and called_threads[0] != loop_thread
    assert ticks >= 3


@pytest.mark.asyncio
async def test_sync_worker_runs_file_sqlite_and_profile_adoption_off_event_loop(tmp_path):
    loop_thread = threading.get_ident()
    adopt_threads: list[int] = []

    engine = create_engine(f"sqlite:///{tmp_path / 'worker.db'}", connect_args={"check_same_thread": False})
    enable_sqlite_foreign_keys(engine)
    models_db.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    try:
        enqueue_sync_item(
            factory,
            operation="settle_ai_ladder_ranked",
            endpoint="/api/v1/ai-ladder/settlements",
            method="POST",
            payload={"game_id": "g1"},
            user_id="1",
            idempotency_key="ladder-settlement:g1",
        )

        client = SimpleNamespace(auth_required=False, bound_user_id="1")
        resp = MagicMock(status_code=200, text="ok")
        resp.json = MagicMock(return_value={"counted": True, "profile": {"rung": 8}})
        client._request = AsyncMock(return_value=resp)

        class SlowLadderRepo:
            def adopt_remote_profile(self, user_id, profile):
                adopt_threads.append(threading.get_ident())
                time.sleep(0.08)
                return True

        worker = SyncWorker(factory, client, ai_ladder_repo=SlowLadderRepo())
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.02)

        tick_task = asyncio.create_task(ticker())
        try:
            synced = await worker.run_sync()
        finally:
            tick_task.cancel()
            await asyncio.gather(tick_task, return_exceptions=True)

        assert synced == 1
        assert adopt_threads == [t for t in adopt_threads if t != loop_thread] and len(adopt_threads) == 1
        assert ticks >= 2
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_repository_dispatcher_offloads_local_tsumego_and_user_games_writes():
    loop_thread = threading.get_ident()
    threads: list[int] = []

    class SlowTsumegoRepo:
        def upsert(self, user_id, problem_id, data):
            threads.append(threading.get_ident())
            time.sleep(0.08)
            return {"success": True}

        def list(self, user_id):
            threads.append(threading.get_ident())
            return {}

    class SlowUserGamesRepo:
        def create(self, **kwargs):
            threads.append(threading.get_ident())
            time.sleep(0.08)
            return {"id": "g1"}

        def list(self, **kwargs):
            threads.append(threading.get_ident())
            return {"games": [], "total": 0}

        def get(self, game_id, user_id):
            threads.append(threading.get_ident())
            return {"id": game_id}

    def slow_enqueue(**kwargs):
        threads.append(threading.get_ident())
        return True

    dispatcher = RepositoryDispatcher(
        connectivity_manager=SimpleNamespace(is_online=False),
        remote_tsumego=SimpleNamespace(),
        remote_kifu=SimpleNamespace(),
        remote_user_games=SimpleNamespace(),
        local_user_game_repo=SlowUserGamesRepo(),
        sync_enqueue_fn=slow_enqueue,
        local_tsumego_progress_repo=SlowTsumegoRepo(),
        remote_client=None,
    )

    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.02)

    tick_task = asyncio.create_task(ticker())
    try:
        await dispatcher.tsumego_update_progress(1, "p1", {"completed": True})
        await dispatcher.user_games_create(1, {"sgf_content": SGF, "id": "g1"})
    finally:
        tick_task.cancel()
        await asyncio.gather(tick_task, return_exceptions=True)

    assert len(threads) == 4
    assert all(t != loop_thread for t in threads)
    assert ticks >= 5


@pytest.mark.asyncio
async def test_adjust_led_brightness_does_not_block_event_loop_on_file_write(tmp_path, monkeypatch):
    from katrain.web import server as srv

    loop_thread = threading.get_ident()
    write_threads: list[int] = []
    done = asyncio.Event()

    def slow_replace(src, dst):
        write_threads.append(threading.get_ident())
        time.sleep(0.10)
        done.set()

    monkeypatch.setattr(srv.os, "replace", slow_replace)

    class _Led:
        guidance_scale = 1.0

        def set_guidance_scale(self, scale):
            self.guidance_scale = scale

    app = SimpleNamespace(
        state=SimpleNamespace(
            led=_Led(),
            led_glow_settled=False,
            led_glow_settled_score=0.0,
            hardware_vision_dir=str(tmp_path),
            vision_pump_loop=asyncio.get_running_loop(),
        )
    )

    start = time.monotonic()
    srv._adjust_led_brightness(
        app,
        {"row": 15, "col": 15, "ok": True, "score": srv.LED_GLOW_TARGET * 4, "area": 450, "clipped": 0.0},
        MagicMock(),
    )
    elapsed = time.monotonic() - start
    assert elapsed < 0.05
    await asyncio.wait_for(done.wait(), timeout=1.0)
    assert write_threads and write_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_is_thread_isolated_sqlite_handles_mocks_and_cycles_without_recursion():
    mock_target = MagicMock()
    assert is_thread_isolated_sqlite(mock_target) is False
    assert await run_sync_db(lambda x: x + 1, 41, target=mock_target) == 42

    cycle_a = SimpleNamespace()
    cycle_b = SimpleNamespace(engine=cycle_a)
    cycle_a.bind = cycle_b
    assert is_thread_isolated_sqlite(cycle_a) is False


@pytest.mark.asyncio
async def test_save_guidance_scale_from_worker_thread_schedules_safely_and_shutdown_flushes(tmp_path, monkeypatch):
    import json
    from fastapi import FastAPI
    from katrain.web import server as srv

    app = FastAPI()
    app.state.hardware_vision_dir = str(tmp_path)
    app.state.vision_pump_loop = asyncio.get_running_loop()
    app.state.session_manager = MagicMock()

    loop_thread = threading.get_ident()
    create_task_threads: list[int] = []
    real_create_task = app.state.vision_pump_loop.create_task

    def spy_create_task(coro, *args, **kwargs):
        create_task_threads.append(threading.get_ident())
        return real_create_task(coro, *args, **kwargs)

    monkeypatch.setattr(app.state.vision_pump_loop, "create_task", spy_create_task)

    def _from_worker():
        srv._save_guidance_scale(app, 0.75, True, 42.3, MagicMock())

    await asyncio.to_thread(_from_worker)
    await asyncio.sleep(0)
    await srv._shutdown_app(app)

    assert create_task_threads == [loop_thread]
    saved = json.loads((tmp_path / "led" / "guidance.json").read_text(encoding="utf-8"))
    assert saved == {"guidance_scale": 0.75, "settled": True, "settled_score": 42.3}


@pytest.mark.asyncio
async def test_repository_dispatcher_user_games_delete_offloads_local_repo():
    loop_thread = threading.get_ident()
    delete_threads: list[int] = []

    class SlowLocalRepo:
        def delete(self, game_id, user_id, remote_confirmed=False):
            delete_threads.append(threading.get_ident())
            assert remote_confirmed is True
            return True

    dispatcher = RepositoryDispatcher(
        connectivity_manager=SimpleNamespace(is_online=True),
        remote_tsumego=SimpleNamespace(),
        remote_kifu=SimpleNamespace(),
        remote_user_games=SimpleNamespace(),
        local_user_game_repo=SlowLocalRepo(),
        sync_enqueue_fn=lambda **kw: True,
        remote_client=SimpleNamespace(delete_user_game=AsyncMock(return_value={"deleted": True})),
    )

    res = await dispatcher.user_games_delete("g1", 7)
    assert res == {"deleted": True}
    assert delete_threads == [t for t in delete_threads if t != loop_thread] and len(delete_threads) == 1


@pytest.mark.asyncio
async def test_tsumego_direct_db_routes_open_query_and_close_session_on_same_worker_thread(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from katrain.web.api.v1.endpoints import auth as auth_ep
    from katrain.web.api.v1.endpoints import tsumego as tsumego_ep

    db_path = tmp_path / "tsumego_direct.db"
    file_engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    enable_sqlite_foreign_keys(file_engine)
    models_db.Base.metadata.create_all(file_engine)
    file_factory = sessionmaker(autocommit=False, autoflush=False, bind=file_engine)

    with file_factory() as seed_db:
        seed_db.add(
            models_db.TsumegoProblem(
                id="p-thread",
                level="10k",
                category="life-death",
                hint="hint",
                board_size=19,
                initial_black=["aa"],
                initial_white=["bb"],
                sgf_content="(;GM[1]SZ[19])",
            )
        )
        seed_db.add(models_db.User(id=1, username="u1", hashed_password="h"))
        seed_db.commit()

    loop_thread = threading.get_ident()
    session_threads: list[int] = []

    def tracking_session_local():
        session_threads.append(threading.get_ident())
        return file_factory()

    monkeypatch.setattr(tsumego_ep, "SessionLocal", tracking_session_local)

    app = FastAPI()
    app.include_router(tsumego_ep.router, prefix="/api/v1/tsumego")
    app.dependency_overrides[auth_ep.get_current_user] = lambda: SimpleNamespace(id=1, username="u1")
    app.dependency_overrides[auth_ep.require_writable_user] = lambda: SimpleNamespace(id=1, username="u1")

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as ac:
            levels = await ac.get("/api/v1/tsumego/levels")
            assert levels.status_code == 200
            upd = await ac.post(
                "/api/v1/tsumego/progress/p-thread",
                json={"completed": True, "attempts": 1, "lastDuration": 5},
            )
            assert upd.status_code == 200
            prog = await ac.get("/api/v1/tsumego/progress")
            assert prog.status_code == 200
            assert prog.json()["p-thread"]["completed"] is True
        assert len(session_threads) == 3
        assert all(t != loop_thread for t in session_threads)
    finally:
        file_engine.dispose()
