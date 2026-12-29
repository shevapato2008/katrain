import argparse
import asyncio
import inspect
import json
import logging
import math
import os
import threading
import time
import httpx
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Optional, Union, Dict

import numpy as np

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect, Depends
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.websockets import WebSocketState
from contextlib import asynccontextmanager, contextmanager, nullcontext

from katrain.web.api.v1.api import api_router
from katrain.web.api.v1.endpoints.ai_ladder import (
    adjudicate_ranked_position,
    analyze_ranked_territory,
    mark_ai_ladder_remote_terminal,
)
from katrain.web.core.box_sso import emit_companion_internal_event
from katrain.web.core.catalog_cache import add_catalog_cache_middleware
from katrain.web.core.config import settings
from katrain.web.core.db import engine as kifu_db_engine, run_sync_db
from katrain.web.core.game_end_rules import is_awaiting_count
from katrain.vision.service import binding_game_identity
from katrain.web.core.physical_play_orchestrator import (
    capture_vision_source,
    publish_current_expected,
    vision_source_is_current,
)
from katrain.web.core.kifu_http_timing import KifuHTTPTimingMiddleware
from katrain.web.core.ranked_session_guard import (
    guard_ai_ladder_ranked_owner,
    guard_ai_ladder_ranked_human_action,
    guard_ai_ladder_ranked_not_ended,
    guard_ai_ladder_ranked_session,
    guard_ai_ladder_ranked_ui_toggle,
    guard_ranked_vision_binding,
    guard_user_has_no_pending_ranked_game,
    is_ai_ladder_ranked_session,
    RankedAnalysisActivity,
    validate_ai_ladder_ranked_players,
)
from katrain.web.session import SessionManager, LobbyManager, Matchmaker
from katrain.web.models import *
from katrain.web.models import EndgameConflict, GameEnd

# 房间聊天单条正文的码点上限。超长拒绝、不截断,理由见发送处。
#
# ⚠️ **这个数与共享侧今天只是碰巧相等,没有任何东西在维持。** 共享侧那个是 env 可配的
# (`platform_core.config.CHAT_MAX_LEN` ← `LOBBY_CHAT_MAX_LEN`,默认同样是 200),运维改一次
# 就分叉,而两边都不会红。本文件上一版在这里写着「四家同口径」—— 那是一条**我自己发明的、
# 没有执行机构的不变式**,和它旁边那些被逐条拆掉的散文属性是同一种东西,所以删掉了。
#
# 不跟着读 env 是**有意的**:katrain 的环境变量一律 `KATRAIN_*` 前缀,而围棋是独立进程、
# 独立部署。读 `LOBBY_CHAT_MAX_LEN` 是串命名空间(那台机器上根本不会设它);另起一个
# `KATRAIN_CHAT_MAX_LEN` 则是**第二个独立旋钮**——看起来配上了,实际要在两台机器上分别设,
# 比硬编码更容易骗人。真要让四家一致,得让这个数在**每一家的源码里都是字面量**(env 解析出来
# 的值,任何读源码的闸都看不见),再由契约钉住。已把这条判据交给共享侧,取值待定。
CHAT_MAX_LEN = 200

#: r1:`EndgameConflict.reason` → 409 detail。`already_ended` 那句与数子旧文案同形 ——
#: kiosk `countFailureMessage`(Task 4)按 `already over` 分支说「这一局已经结束了」。
ENDGAME_CONFLICT_DETAIL = {
    "already_ended": "Game is already over",
    "position_changed": "Position changed while counting",
    "stale_turn": "timeout rejected: stale_turn",
    "clock_not_expired": "timeout rejected: clock_not_expired",
    "not_your_turn": "Not your turn",
    "remote_ended": "Ranked game has ended on another device",
}


async def _receive_box_pvp_message(upstream, *, capture_source, check_user, transform):
    """Fix this receive's source before awaiting, including the first receive after a bind."""
    source = capture_source() if capture_source is not None else None
    payload = json.loads(await upstream.recv())
    check_user()
    return transform(payload, source) if capture_source is not None else transform(payload)


def _apply_pvp_box_state(app, local_session_id: str, state: dict, *, source, catch_up_current_binding=False) -> dict:
    """Merge the room's authority before publishing its current physical binding."""
    manager = app.state.session_manager
    session = manager.get_session(local_session_id)
    if source[1] is not session or source[2] != binding_game_identity(session):
        return session.last_state
    if source[3] != app.state.box_sso.active_generation:
        return session.last_state
    if app.state.pvp_box_bridge.rooms.for_local(source[3], local_session_id) is not source[4]:
        return session.last_state
    bridge = app.state.pvp_box_bridge
    state = bridge.newer_state(session.last_state, state)
    if state.get("end_result") and not state.get("awaiting_count"):
        session.game_ended = True
    session.last_state = state
    physical_play = getattr(app.state, "physical_play", None)
    vision = getattr(app.state, "vision", None)
    publish_source = source[0]
    if not vision_source_is_current(vision, publish_source):
        # A persistent room stream is independent of one physical confirmation/bind.
        # The single frame crossing bind may be its last frame until the user moves.
        # Catch up only the SAME still-current room from its merged authority, never
        # by assigning a new epoch to the received payload.
        if not (
            catch_up_current_binding
            and getattr(vision, "bound_session_id", None) == local_session_id
            and source[2] == binding_game_identity(session)
        ):
            return state
        publish_source = capture_vision_source(vision, local_session_id, session)
    if physical_play is not None:
        physical_play.on_game_state(None, source=publish_source)
    elif vision is not None:
        publish_current_expected(vision, local_session_id, session, publish_source)
    return state


@contextmanager
def _vision_game_replacement(app, session):
    """A replaced local game ends its physical binding; the new game binds normally."""
    from katrain.vision.service import VisionService

    vision = getattr(app.state, "vision", None)
    source = (
        capture_vision_source(vision, session.session_id, session)
        if isinstance(vision, VisionService) and vision.bound_session_id == session.session_id
        else None
    )
    try:
        yield
    finally:
        epoch = vision.invalidate_replaced_game(source) if source is not None else None
        if epoch is not None:
            orchestrator = getattr(app.state, "physical_play", None)

            def cleanup():
                # A REST worker may finish after the loop has already bound the next game.
                if vision.binding_epoch != epoch or vision.bound_session_id is not None:
                    return
                if orchestrator is not None and orchestrator.binding_source == source:
                    orchestrator.on_unbind()
                app.state.ranked_vision_binding = None
                tracker = getattr(app.state, "engine_recovery", None)
                if tracker is not None:
                    tracker.clear()

            loop = getattr(orchestrator, "_loop", None) or getattr(app.state.session_manager, "_loop", None)
            try:
                on_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                on_loop = False
            if loop is not None and not on_loop:
                loop.call_soon_threadsafe(cleanup)
            else:
                cleanup()


def _terminal_of(session):
    """这一局的终局事实(`WebGame.terminal`);没有、或会话是替身(MagicMock 属性)时为 None。"""
    terminal = getattr(getattr(getattr(session, "katrain", None), "game", None), "terminal", None)
    return terminal if isinstance(terminal, GameEnd) else None


def _kiosk_game_terms(settings: dict, default_komi: float, default_rules: str) -> tuple[int, float, str]:
    """kiosk 三屏送来的盘面条件,**在 kiosk 这条端点上 fail-closed**。

    两条,都只管 kiosk 自己那几个 mode(`free` / `ranked` / `pvp_local`):

    ① **让子局的 komi 归零。** 白方的补偿由 KataGo 按规则自动加
       (chinese = `WHB_N`,`KataGo/cpp/game/rules.cpp:292`;补偿是引擎从盘面初始
       黑子数自己算的,不看 `HA` —— `boardhistory.cpp:379-401` + `:442-455`),
       komi 再写一遍就补两遍。kiosk 前端已经保证送 0(`utils/setupOptions.ts`
       的 `resolveGameTerms`),这里是第二道 —— 判胜负的数落进棋谱,错了看不出来。

       **判据是 `>= 2` 不是 `> 0`**:`HA[1]` 不摆子,KataGo 的补偿判据也是
       `blackTurnAdvantage <= 1 → 0`(`boardhistory.cpp:397-399`);而「让先」
       在 kiosk 的枚举里是独立一档(handicap=0 / komi=0),不该由这条规则管。

    ② **`color` 只认 black / white。** `human_bw = "B" if color == "black" else "W"`
       对任何别的值都落到白 —— 送个 `"guess"` 进来不是 50% 坐白,是 100% 坐白。
       kiosk 的「猜先」在前端就掷完了(`AiSetupPage.tsx` 的 `drawSeat`),
       这里挡的是将来任何一版客户端想当然地把 `"nigiri"` 直接发过来。

    ⚠️ **这道兜底只长在 kiosk 那三个 mode 上**(`free` / `ranked` / `pvp_local`,
    都走 `POST /api/game/setup`)。**绕过它的那条路是 `POST /api/new-game`** ——
    那里 `request.handicap` / `request.komi` 原样透传给 `_do_new_game`(见上面
    `mode == "newgame"` 那一支)。前端的出口是 `src/api.ts` 的 `API.newGame`,
    今天 kiosk 侧**零调用者**(唯一调用者是 galaxy 的 `AiSetupPage.tsx:271`),
    而「零调用者」这个前提由
    `src/kiosk/__tests__/kioskNewGameBoundary.test.ts` 钉着 —— 哪天有人在 kiosk 里
    用了它,那条闸会红并指回这里。

    ⚠️ **这两条只加在 kiosk 分支,不加进 `_do_new_game`。**
    `_do_new_game` 同时服务 galaxy 的 `NewGameDialog` —— 那边让子和贴目是两个
    自由数字框(`src/components/NewGameDialog.tsx:285` 和 `:305`),没有任何耦合,
    用户输进去的 6.5 就是他要的 6.5。在那一层归零 = 把用户亲手输的数悄悄改掉,
    方向和这里要修的毛病一模一样,只是反过来。
    """
    handicap = int(settings.get("handicap", 0) or 0)
    komi = float(settings.get("komi", default_komi))
    if handicap >= 2 and komi != 0:
        komi = 0.0
    rules = settings.get("rules", default_rules)
    return handicap, komi, rules


def _count_result(score):
    """目差 → 终局结果(正数黑领先)。数子与双停补分(Task 5)共用同一种格式。返回 `(result, winner_color)`。"""
    if score >= 0:
        return f"B+{abs(score):.1f}", "B"
    return f"W+{abs(score):.1f}", "W"


class RankedTerritoryRequest(BaseModel):
    session_id: str
    request_id: str = Field(min_length=1, max_length=64)


def _new_terminal(session, before):
    """派发之后这一局的终局事实,**仅当它是这次派发造出来的**(与 `before` 不是同一个);否则 None。

    评审 r1 M1:只看「这局结束过没有」的话,撞上已结束的认输 / 超时 / 落子也会进收尾 —— 排在正在补分的那次收尾
    后面等最多 15 秒,还可能再补一次分。认输 / 超时另有 `wrote` 闸。"""
    after = _terminal_of(session)
    return after if after is not None and after is not before else None


def _json_safe(obj):
    """Recursively convert numpy scalars/arrays to native Python types.

    Vision events are built from numpy arrays (``np.where`` yields ``np.int64``
    coordinates). ``WebSocket.send_json`` uses the stdlib JSON encoder, which rejects
    numpy scalars — an unhandled encode error in the /ws/vision send loop silently
    kills the socket and freezes the kiosk. Sanitise every payload before sending so
    a numpy value in ANY event type can never take the socket down.
    """
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, np.generic):
        return obj.item()
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    return obj


async def _guard_ai_ladder_cloud_active(app: FastAPI, session, current_user) -> None:
    """Fail closed before a ranked board mutation when another device ended it."""
    if not is_ai_ladder_ranked_session(session):
        return
    snapshot = guard_ai_ladder_ranked_owner(session, current_user, "ranked lifecycle")
    if getattr(session, "ai_ladder_remote_ended", False):
        raise HTTPException(status_code=409, detail="Ranked game has ended on another device")
    try:
        if getattr(app.state, "remote_client", None) and getattr(app.state, "repository_dispatcher", None):
            if str(getattr(app.state.remote_client, "bound_user_id", "")) != str(current_user.id):
                raise HTTPException(status_code=401, detail="Cloud session does not match local user")
            lifecycle = await app.state.remote_client.get_ai_ladder_game_status(snapshot.game_id)
            if not isinstance(lifecycle, dict) or lifecycle.get("game_id") != snapshot.game_id:
                raise RuntimeError("Invalid ranked lifecycle response")
            lifecycle_state = lifecycle.get("state")
        else:
            lifecycle = app.state.ai_ladder_repo.get_game_lifecycle(user_id=current_user.id, game_id=snapshot.game_id)
            lifecycle_state = getattr(lifecycle, "state", "settled")
    except HTTPException:
        raise
    except Exception as exc:
        logging.getLogger("katrain_web").warning("Could not verify ranked lifecycle: %s", exc)
        raise HTTPException(status_code=503, detail="Ranked game status is temporarily unavailable") from exc
    if lifecycle_state == "active":
        return
    if lifecycle_state not in {"pending_settlement", "settled"}:
        raise HTTPException(status_code=503, detail="Ranked game status is temporarily unavailable")
    mark_ai_ladder_remote_terminal(session, lifecycle)
    raise HTTPException(status_code=409, detail="Ranked game has ended on another device")


@asynccontextmanager
async def lifespan(app: FastAPI):
    log = logging.getLogger("katrain_web")

    if settings.KATRAIN_MODE == "board":
        # ── Board mode startup (design.md Section 4.9) ──
        await _lifespan_board(app, log)
    else:
        # ── Server mode startup (existing logic, unchanged) ──
        await _lifespan_server(app, log)

    try:
        yield
    finally:
        await _shutdown_app(app)


async def _shutdown_app(app):

    # ── Shutdown ──
    kifu_search = getattr(app.state, "kifu_search_client", None)
    if kifu_search is not None:
        await kifu_search.aclose()
    # Stop new reset submissions before any owner is torn down.
    recovery = getattr(app.state, "usb_hub_recovery", None)
    if recovery is not None:
        await asyncio.to_thread(recovery.stop)
    geometry_calibration = getattr(app.state, "geometry_calibration", None)
    if geometry_calibration:
        geometry_calibration.stop()

    # Vision service shutdown (board mode)
    vision = getattr(app.state, "vision", None)
    if vision:
        vision.stop()
    vision_poller = getattr(app.state, "vision_poller_task", None)
    if vision_poller:
        vision_poller.cancel()
    vision_pump = getattr(app.state, "vision_pump_task", None)
    if vision_pump:
        vision_pump.cancel()

    physical_play = getattr(app.state, "physical_play", None)
    if physical_play:
        await physical_play.shutdown()

    # LED service shutdown (board mode) — stop() does a final CLEAR! blackout.
    led_failsafe = getattr(app.state, "led_failsafe_task", None)
    if led_failsafe:
        led_failsafe.cancel()
    led = getattr(app.state, "led", None)
    if led:
        led.stop()

    # Capture service shutdown (board mode)
    capture = getattr(app.state, "capture", None)
    if capture:
        capture.stop()
    camera_hub = getattr(app.state, "camera_hub", None)
    if camera_hub:
        camera_hub.stop()

    if settings.KATRAIN_MODE == "board":
        connectivity = getattr(app.state, "connectivity_manager", None)
        if connectivity:
            await connectivity.stop()
        remote_client = getattr(app.state, "remote_client", None)
        if remote_client:
            await remote_client.close()
    else:
        runtime = getattr(app.state, "pvp_lobby_bots", None)
        if runtime is not None:
            await runtime.stop()
        live_service = getattr(app.state, "live_service", None)
        if live_service:
            await live_service.stop()
    collector = getattr(app.state, "error_collector", None)
    if collector is not None:
        await asyncio.to_thread(collector.stop)
    for attr in (
        "cleanup_task",
        "ai_ladder_heartbeat_task",
        "report_settlement_task",
        "wechat_reconciliation_task",
        "health_report_task",
    ):
        task = getattr(app.state, attr, None)
        if task:
            task.cancel()
    app.state.session_manager.clear_spectator_presence()
    app.state.session_manager.cleanup_expired()

    guidance_task = getattr(app.state, "_guidance_persist_task", None)
    if guidance_task is not None and not guidance_task.done():
        try:
            await guidance_task
        except asyncio.CancelledError:
            pass
    with _guidance_persist_lock:
        leftover_guidance = getattr(app.state, "_latest_guidance_persist_payload", None)
        app.state._latest_guidance_persist_payload = None
    if leftover_guidance is not None:
        await asyncio.to_thread(_write_guidance_scale_sync, *leftover_guidance, logging.getLogger("katrain_web"))


async def _lifespan_server(app: FastAPI, log):
    """Server mode initialization — existing logic, unchanged."""
    from katrain.web.core.config import assert_secret_key_is_safe

    # 必须是这个函数的第一件事——挡在任何 DB 连接、engine router 初始化之前。
    # 拿不到显式注入的 SECRET_KEY 就不允许服务端继续启动：仓库里的字面量默认值
    # 谁都读得到，凭它能自签任意用户的 token。
    assert_secret_key_is_safe(settings.KATRAIN_MODE, settings.SECRET_KEY)

    from katrain.web.core.auth import SQLAlchemyUserRepository
    from katrain.web.core.game_repo import GameRepository
    from katrain.web.core.user_game_repo import UserGameRepository, UserGameAnalysisRepository
    from katrain.web.core.ai_ladder_ranked import AiLadderRankedRepository
    from katrain.web.core.db import SessionLocal

    # 唯一的库接缝。调用方（测试）可以在进 `TestClient(app)` / 触发 lifespan **之前**
    # 设 `app.state.session_factory`，这里就用它；生产没人设 → 退回全局 `SessionLocal`，
    # 行为与改动前逐字相同。
    #
    # 为什么必须是这里、而不是让调用方设 `app.state.user_repo`：下面那六行会**无条件
    # 覆盖** `app.state` 上的全部六个 repo。注入发生在 `TestClient` 之前、覆盖发生在
    # 之后，于是调用方精心准备的库从头到尾一行没写过 —— 而测试还是绿的。
    # 2026-08-23 实测的完整链路记在 `tests/conftest.py`。
    session_factory = getattr(app.state, "session_factory", None) or SessionLocal
    app.state.session_factory = session_factory

    from katrain.web.core.baipu_history import BaipuHistoryRepository
    from katrain.web.core.baipu_history_sync import BaipuHistoryService

    history_repo = getattr(app.state, "baipu_history_repo", None) or BaipuHistoryRepository(session_factory)
    app.state.baipu_history_repo = history_repo

    repo = SQLAlchemyUserRepository(session_factory)
    repo.init_db()

    if getattr(app.state, "baipu_history_service", None) is None:
        app.state.baipu_history_service = BaipuHistoryService(history_repo)

    game_repo = GameRepository(session_factory)
    user_game_repo = UserGameRepository(session_factory)
    user_game_analysis_repo = UserGameAnalysisRepository(session_factory)
    ai_ladder_repo = AiLadderRankedRepository(session_factory)

    _reconcile_membership_reservations(session_factory)

    # Reconcile any credit reservations stuck after a previous crash.
    try:
        from katrain.web.core import billing

        _s2 = session_factory()
        try:
            billing.reconcile_stale_reservations(_s2, settings.BILLING_RESERVATION_TTL_SEC)
        finally:
            _s2.close()
    except Exception as e:  # pragma: no cover - defensive
        log.warning(f"Billing reconcile skipped: {e}")

    # Settle any report tasks that reached a terminal state while the server was
    # down. Report reservations are excluded from the generic TTL reconcile above
    # (billing.LONG_RUNNING_REASONS) precisely so this dedicated, terminal-state-driven
    # settlement is the only thing that ever resolves them.
    try:
        from katrain.web.core import report_settlement

        _s3 = session_factory()
        try:
            report_settlement.settle_finished_reports(_s3)
        finally:
            _s3.close()
    except Exception as e:  # pragma: no cover - defensive
        log.warning(f"Report settlement skipped: {e}")

    # 结算器只按 ReportTask 行遍历，够不着「任务行本身已经不存在了」（级联删棋谱
    # 带走了任务行）和「卡在 authorizing 半路」这两类钱。同样在启动时兜底一次。
    try:
        from katrain.web.core import report_reaper

        _s_reaper = session_factory()
        try:
            report_reaper.reap_orphaned_report_charges(_s_reaper)
            report_reaper.reap_stale_authorizing(_s_reaper)
        finally:
            _s_reaper.close()
    except Exception as e:  # pragma: no cover - defensive
        log.warning(f"Report reaper skipped: {e}")

    # 给存量余额补开账账本行（幂等，收敛后不再动）。必须是循环到底的那个函数——
    # 单批的 backfill_opening_balances 会把 batch 之外的用户永久留在不一致状态。
    # 见 katrain/web/core/migrations_opening_balance.py。
    try:
        from katrain.web.core.migrations_opening_balance import backfill_all_opening_balances

        _s4 = session_factory()
        try:
            backfill_all_opening_balances(_s4)
        finally:
            _s4.close()
    except Exception as e:  # pragma: no cover - defensive
        log.warning(f"Opening balance backfill skipped: {e}")

    app.state.user_repo = repo
    app.state.game_repo = game_repo
    app.state.user_game_repo = user_game_repo
    app.state.user_game_analysis_repo = user_game_analysis_repo
    # 成长屏「能力诊断」:跨报告汇总你执的那一方的逐手评级。
    from katrain.web.core.report_diagnosis_repo import ReportDiagnosisRepository

    app.state.report_diagnosis_repo = ReportDiagnosisRepository(session_factory)
    # 成长屏「近一年练棋日历」:逐日数对局与首次解题(盒上只在连不上云端时兜底)。
    from katrain.web.core.growth_activity import GrowthActivityRepository

    app.state.growth_activity_repo = GrowthActivityRepository(session_factory)
    app.state.ai_ladder_repo = ai_ladder_repo
    app.state.ai_ladder_authoritative = True
    app.state.report_session_factory = session_factory
    app.state.lobby_manager = LobbyManager()
    app.state.matchmaker = Matchmaker()

    # Initialize Engine Clients and Router (cloud client attached iff CLOUD_KATAGO_URL set)
    from katrain.web.core.router import build_router

    app.state.router = build_router(settings.LOCAL_KATAGO_URL, settings.CLOUD_KATAGO_URL)

    manager = app.state.session_manager
    try:
        from katrain.web.interface import WebKaTrain

        kt = WebKaTrain(force_package_config=False, enable_engine=False)

        engine_cfg = kt.config("engine")
        if settings.LOCAL_KATAGO_URL and engine_cfg.get("http_url") != settings.LOCAL_KATAGO_URL:
            if engine_cfg.get("backend") == "http":
                print(f"Syncing KataGo URL to {settings.LOCAL_KATAGO_URL} from environment")
                kt.update_config("engine/http_url", settings.LOCAL_KATAGO_URL)
                kt.save_config("engine")
                engine_cfg = kt.config("engine")

        engine_cfg = kt.config("engine")
        if engine_cfg.get("backend") == "http":
            import httpx

            logging.getLogger("httpx").setLevel(logging.WARNING)
            logging.getLogger("httpcore").setLevel(logging.WARNING)
            url = engine_cfg.get("http_url")
            health = engine_cfg.get("http_health_path", "/health")
            full_url = f"{url.rstrip('/')}/{health.lstrip('/')}"
            print(f"Testing KataGo Engine at {full_url}...")
            try:
                async with httpx.AsyncClient(trust_env=False) as client:
                    resp = await client.get(full_url, timeout=5.0)
                    if resp.status_code == 200:
                        print(f"KataGo Engine is reachable: {resp.json()}")
                    else:
                        print(f"WARNING: KataGo Engine returned status {resp.status_code}")
            except Exception as e:
                print(f"WARNING: Failed to connect to KataGo Engine: {e}")

    except Exception as e:
        log.error(f"Initialization failed: {e}")

    manager.attach_loop(asyncio.get_running_loop())
    from katrain.web.core.pvp_lobby_bots import PvpLobbyBotRuntime

    app.state.pvp_lobby_bots = PvpLobbyBotRuntime(app)
    await app.state.pvp_lobby_bots.start()
    app.state.cleanup_task = asyncio.create_task(_cleanup_loop(manager))
    app.state.ai_ladder_heartbeat_task = asyncio.create_task(_ai_ladder_heartbeat_loop(app))
    # Board mode never spends locally (billing is proxied to the cloud, see
    # billing.py's module docstring) so this loop only runs in server mode.
    app.state.report_settlement_task = asyncio.create_task(_report_settlement_loop(session_factory))
    app.state.wechat_reconciliation_task = asyncio.create_task(_wechat_payment_reconciliation_loop(session_factory))

    # Initialize Live Broadcasting Service
    from katrain.web.live import create_live_service

    live_service = create_live_service()
    app.state.live_service = live_service
    try:
        await live_service.start()
        log.info("Live broadcasting service started")
    except Exception as e:
        log.warning(f"Failed to start live service: {e}")

    # ── Tutorial Module (V2 — database-backed) ─────────────────────────────
    log.info("Tutorial V2: using database-backed tutorials")

    # ── Platform Manager (cross-platform online play) ─────────────────────
    _init_platform_manager(app, manager, log)

    if settings.KIFU_SEARCH_BACKEND == "elasticsearch":
        from katrain.web.kifu.search_es import AsyncElasticsearchClient, SearchSettings

        app.state.kifu_search_client = AsyncElasticsearchClient(SearchSettings.from_env(role="read"))

    # Config-check verdicts and error collection for the admin console; server mode only. Started
    # last so that a failure earlier in startup cannot leave the handler attached to the root logger.
    from katrain.web.core import error_collector, health_report

    app.state.error_collector = error_collector.ErrorCollector(
        "web", error_collector.factory_for(session_factory)
    ).start()
    app.state.health_report_task = asyncio.create_task(
        health_report.report_forever(
            session_factory, "web", lambda: health_report.web_checks(settings), extra=app.state.error_collector.stats
        )
    )


def _init_platform_manager(app, session_manager, log):
    """Initialize platform manager and adapters. Shared by both server and board modes."""
    from katrain.web.platforms.manager import PlatformManager
    from katrain.web.platforms.gateway import PlatformCommandGateway
    from katrain.web.platforms.credentials import PlatformCredentialStore

    platform_cred_store = PlatformCredentialStore()
    platform_manager = PlatformManager(session_manager, credential_store=platform_cred_store)
    platform_manager.on_online_game_finished = lambda session, ctx, result: _record_ogs_online_game(
        session, ctx, result, app
    )
    app.state.platform_manager = platform_manager
    app.state.platform_gateway = PlatformCommandGateway(platform_manager, session_manager)

    # Engine-move failure recovery (Task 7, B5/M1/M4/m2): bounded retry + episode
    # tracking for the vision poller's platform/engine-play branch. Always wired up
    # (not gated on vision being enabled) so it's available uniformly wherever the
    # gateway is; the poller is the only consumer.
    from katrain.web.core.engine_recovery import EngineRecoveryConfig, EngineRecoveryTracker

    app.state.engine_recovery_config = EngineRecoveryConfig()
    app.state.engine_recovery = EngineRecoveryTracker(app.state.engine_recovery_config)

    for adapter_path, name in [
        ("katrain.web.platforms.ogs.adapter", "OGS"),
        ("katrain.web.platforms.fox.adapter", "Fox"),
        ("katrain.web.platforms.golaxy.adapter", "Golaxy"),
    ]:
        try:
            import importlib

            mod = importlib.import_module(adapter_path)
            adapter_cls = getattr(mod, f"{name}Adapter")
            platform_manager.register_adapter(adapter_cls())
            log.info(f"{name} platform adapter registered")
        except Exception as e:
            log.warning(f"Failed to register {name} adapter: {e}")


async def _lifespan_board(app: FastAPI, log):
    try:
        await _initialize_board(app, log)
    except BaseException:
        await _stop_board_hardware(app)
        raise


async def _stop_board_hardware(app):
    """Partial startup must not strand an owner or start a late reset."""
    for name in ("vision_poller_task", "vision_pump_task", "led_failsafe_task"):
        task = getattr(app.state, name, None)
        if task is not None:
            task.cancel()
    for name in ("usb_hub_recovery", "geometry_calibration", "vision", "capture", "led", "camera_hub"):
        owner = getattr(app.state, name, None)
        if owner is not None:
            try:
                await asyncio.to_thread(owner.stop)
            except Exception:
                logging.getLogger("katrain_web").exception("Could not stop %s after partial board startup", name)


async def _initialize_board(app: FastAPI, log):
    """Board mode initialization — design.md Section 4.9."""
    from functools import partial

    from katrain.web.core.auth import SQLAlchemyUserRepository
    from katrain.web.core.user_game_repo import UserGameRepository, UserGameAnalysisRepository
    from katrain.web.core.ai_ladder_ranked import AiLadderRankedRepository
    from katrain.web.core.tsumego_progress_repo import LocalTsumegoProgressRepository
    from katrain.web.core.db import SessionLocal
    from katrain.web.core.remote_client import RemoteAPIClient
    from katrain.web.core.sync_worker import SyncWorker
    from katrain.web.core.connectivity import ConnectivityManager
    from katrain.web.core.repository import (
        RepositoryDispatcher,
        RemoteTsumegoRepository,
        RemoteKifuRepository,
        RemoteUserGameRepository,
        enqueue_sync_item,
    )

    log.info(f"Starting in BOARD mode (device={settings.DEVICE_ID[:8]}..., remote={settings.REMOTE_API_URL})")

    # 与 `_lifespan_server` 同一条接缝：调用方可在触发 lifespan 之前设
    # `app.state.session_factory`；没人设 → 全局 `SessionLocal`，行为逐字不变。
    # 两支必须一起改 —— 只修一支等于把同一个缺陷留在另一半。
    session_factory = getattr(app.state, "session_factory", None) or SessionLocal
    app.state.session_factory = session_factory

    from katrain.web.core.baipu_history import BaipuHistoryRepository
    from katrain.web.core.baipu_history_sync import BaipuHistoryService

    history_repo = getattr(app.state, "baipu_history_repo", None) or BaipuHistoryRepository(session_factory)
    app.state.baipu_history_repo = history_repo

    # Local SQLite — create only the core tables needed for offline
    repo = SQLAlchemyUserRepository(session_factory)
    repo.init_db()
    app.state.user_repo = repo

    local_user_game_repo = UserGameRepository(session_factory)
    local_user_game_analysis_repo = UserGameAnalysisRepository(session_factory)
    local_tsumego_progress_repo = LocalTsumegoProgressRepository(session_factory)
    app.state.user_game_repo = local_user_game_repo
    app.state.user_game_analysis_repo = local_user_game_analysis_repo
    # 盒子上报告在云端,这一份只在连不上云端时兜底(本机库里通常没有逐手数据 ⇒ 0 份,
    # 端点据此标 local_cache,屏上说「读不到云端的报告」)。
    from katrain.web.core.report_diagnosis_repo import ReportDiagnosisRepository

    app.state.report_diagnosis_repo = ReportDiagnosisRepository(session_factory)
    # 成长屏「近一年练棋日历」:逐日数对局与首次解题(盒上只在连不上云端时兜底)。
    from katrain.web.core.growth_activity import GrowthActivityRepository

    app.state.growth_activity_repo = GrowthActivityRepository(session_factory)
    app.state.ai_ladder_repo = AiLadderRankedRepository(session_factory)
    # The board keeps an optimistic local profile so a completed game remains durable
    # through an outage. The cloud reservation/finalizer is canonical across devices;
    # the settlement outbox below replaces this profile with the cloud reply.
    app.state.ai_ladder_authoritative = True
    app.state.tsumego_progress_repo = local_tsumego_progress_repo
    app.state.report_session_factory = session_factory

    # Remote API client
    remote_client = RemoteAPIClient(
        base_url=settings.REMOTE_API_URL,
        device_id=settings.DEVICE_ID,
        health_timeout=float(os.getenv("KATRAIN_HEALTH_CHECK_TIMEOUT", "10.0")),
    )
    app.state.remote_client = remote_client

    # Strict SSO uses its explicit bridge (S4 keeps cloud tokens at identity);
    # it must never restore a retired device-wide cloud credential.
    from katrain.web.core.box_sso import strict_box_sso_enabled

    if not strict_box_sso_enabled():
        try:
            from katrain.web.core.credentials import load_refresh_token

            saved_token = load_refresh_token(settings.DEVICE_ID)
            if saved_token:
                remote_client.set_refresh_token(saved_token)
                log.info("Restored refresh token from credentials store")
        except Exception as e:
            log.debug(f"No saved credentials: {e}")

    # Replay rows are their own durable outbox and share the existing worker lock.
    history_service = getattr(app.state, "baipu_history_service", None)
    if history_service is None:
        history_service = BaipuHistoryService(history_repo, remote_client=remote_client)
        app.state.baipu_history_service = history_service

    # Sync worker
    sync_worker = SyncWorker(
        session_factory,
        remote_client,
        ai_ladder_repo=app.state.ai_ladder_repo,
        baipu_sync=history_service.sync_pending,
    )
    history_service.wake_sync = sync_worker.run_sync
    sync_worker.recover_stale_leases()
    app.state.sync_worker = sync_worker

    # Connectivity manager
    connectivity = ConnectivityManager(remote_client, sync_worker)
    app.state.connectivity_manager = connectivity
    history_service.connectivity = connectivity

    # Repository dispatcher
    sync_fn = partial(enqueue_sync_item, session_factory, device_id=settings.DEVICE_ID)
    # Also reachable outside the dispatcher: a ranked settlement is written by the
    # authoritative local path, not by the online/offline repository routing, but it
    # still has to reach the cloud through the same one queue.
    app.state.sync_enqueue_fn = sync_fn
    dispatcher = RepositoryDispatcher(
        connectivity_manager=connectivity,
        remote_tsumego=RemoteTsumegoRepository(remote_client),
        remote_kifu=RemoteKifuRepository(remote_client),
        remote_user_games=RemoteUserGameRepository(remote_client),
        local_user_game_repo=local_user_game_repo,
        sync_enqueue_fn=sync_fn,
        local_tsumego_progress_repo=local_tsumego_progress_repo,
        remote_client=remote_client,
    )
    app.state.repository_dispatcher = dispatcher

    # Engine: local KataGo for fast offline play; cloud attached iff CLOUD_KATAGO_URL is set
    # so AI 支招 (is_analysis) reaches the strong cloud GPU while play/领地/图表 stay local (Wave B #4).
    from katrain.web.core.router import build_router

    app.state.router = build_router(settings.LOCAL_KATAGO_URL, settings.CLOUD_KATAGO_URL)

    # NOT placeholders -- these are the same real LobbyManager/Matchmaker the server mode
    # builds above, and the box's lobby is LIVE: /ws/lobby is registered unconditionally
    # (no KATRAIN_MODE branch guards it), the kiosk LobbyPage really connects to it, and a
    # match here really calls create_multiplayer_session. The word "placeholder" used to sit
    # on this line and it did damage: it was cited (as "server.py:353") in the four-game
    # shared baseline `smartbox-software/superpowers/shared/lobby-consensus.md:23` to rule
    # board mode out as evidence -- which is how "box = thin client" got settled on a survey
    # where the only deployment that owns a physical board was excluded. Say what is true.
    #
    # What IS board-specific is the line below: with no game_repo, a multiplayer result is
    # never recorded on a box.
    app.state.lobby_manager = LobbyManager()
    app.state.matchmaker = Matchmaker()
    app.state.game_repo = None  # Multiplayer results are not recorded in board mode

    # The box keeps only a physical mirror. Central owns the room and result.
    from katrain.web.core.pvp_box_bridge import PvpBoxBridge, PvpBoxRooms

    rooms = PvpBoxRooms()

    def make_pvp_mirror(local_user_id: int, color: str, central_session_id: str) -> str:
        session = app.state.session_manager.create_multiplayer_session(
            local_user_id if color == "B" else -1,
            local_user_id if color == "W" else -1,
            initial_game_type="pvp_lobby",
            skip_initial_analysis=True,
        )
        session.owner_user_id = local_user_id
        session.central_session_id = central_session_id
        session.katrain.deliver_analysis = False
        session.katrain.platform_my_color = color
        session.last_state = session.katrain.get_state()
        return session.session_id

    app.state.pvp_box_bridge = PvpBoxBridge(
        remote_client, app.state.box_sso, rooms, make_pvp_mirror, app.state.session_manager.remove_session
    )
    previous_session_removed = app.state.session_manager.on_session_removed

    def on_box_session_removed(session):
        rooms.discard_local(session.session_id)
        if previous_session_removed is not None:
            previous_session_removed(session)

    app.state.session_manager.on_session_removed = on_box_session_removed

    async def revoke_pvp_generation(generation: int) -> None:
        bridge = app.state.pvp_box_bridge
        for room in bridge.revoke_generation(generation):
            app.state.session_manager.remove_session(room.local_session_id)

    async def notify_companion_sso_revoked(old_generation: int) -> None:
        await emit_companion_internal_event(
            app,
            "/api/internal/sso-revoked",
            {"old_generation": old_generation},
            wait=True,
        )

    app.state.box_sso.on_revoke_generation = revoke_pvp_generation
    app.state.box_sso.add_revoke_listener(notify_companion_sso_revoked)

    manager = app.state.session_manager
    try:
        from katrain.web.interface import WebKaTrain

        kt = WebKaTrain(force_package_config=False, enable_engine=False)
        engine_cfg = kt.config("engine")
        log.info(
            f"Board engine profile: max_visits={engine_cfg.get('max_visits')}, "
            f"fast_visits={engine_cfg.get('fast_visits')}, max_time={engine_cfg.get('max_time')}"
        )
    except Exception as e:
        log.error(f"Board mode initialization warning: {e}")

    manager.attach_loop(asyncio.get_running_loop())
    app.state.cleanup_task = asyncio.create_task(_cleanup_loop(manager))
    app.state.ai_ladder_heartbeat_task = asyncio.create_task(_ai_ladder_heartbeat_loop(app))

    # Start connectivity monitoring (do NOT start live_service in board mode)
    connectivity.start()

    vision_config = getattr(settings, "_vision_config", None)
    capture_config = getattr(settings, "_capture_config", None)
    hardware_vision_dir = getattr(settings, "_hardware_vision_dir", None)
    # 引导亮度也落在这个目录下(`led/guidance.json`),所以 LED 那段要能读到它。
    app.state.hardware_vision_dir = hardware_vision_dir

    # Initialise optional camera surfaces. The shared hub keeps recovering when
    # UVC is temporarily absent, including while recognition is idle.
    app.state.camera_hub = None
    app.state.vision = None
    app.state.vision_ws_clients = {}
    app.state.vision_move_queue = None
    app.state.vision_pump_wake = None
    app.state.vision_pump_loop = None
    app.state.vision_pump_task = None
    app.state.vision_poller_task = None
    app.state.capture = None
    app.state.baipu_collect = False
    app.state.geometry = None
    app.state.geometry_calibration = None
    app.state.hardware_vision_store = None
    app.state.physical_play = None
    app.state.physical_play_config = None
    usb_startup_check = _prepare_usb_hub_recovery(app)

    # One physical camera owner shared by capture, calibration, and recognition.
    from katrain.web.core.device_lease import DeviceBusy

    camera_hub = None
    hardware_vision_state = None
    if (vision_config and vision_config.enabled) or (capture_config and capture_config.enabled):
        from katrain.web.core.camera_hub import CameraHub, CameraHubConfig

        if vision_config and vision_config.enabled and capture_config and capture_config.enabled:
            vision_camera = (vision_config.camera_device, vision_config.camera_width, vision_config.camera_height)
            capture_camera = (capture_config.camera_device, capture_config.width, capture_config.height)
            if vision_camera != capture_camera:
                raise RuntimeError(
                    "Vision and capture must use the same camera device and resolution when sharing CameraHub: "
                    f"vision={vision_camera}, capture={capture_camera}"
                )
        if capture_config and capture_config.enabled:
            camera_device = capture_config.camera_device
            camera_width = capture_config.width
            camera_height = capture_config.height
        else:
            camera_device = vision_config.camera_device
            camera_width = vision_config.camera_width
            camera_height = vision_config.camera_height

        if hardware_vision_dir:
            from katrain.web.core.hardware_vision_state import (
                CAMERA_STRATEGY_HARDWARE_AUTO_THEN_LOCK,
                HardwareVisionStateStore,
            )

            hardware_vision_store = HardwareVisionStateStore(Path(hardware_vision_dir).expanduser())
            hardware_vision_state = hardware_vision_store.load_current(
                camera_device,
                camera_width,
                camera_height,
            )
            app.state.hardware_vision_store = hardware_vision_store

        persisted_lock_exposure = bool(
            hardware_vision_state is not None
            and hardware_vision_state.profile.strategy == CAMERA_STRATEGY_HARDWARE_AUTO_THEN_LOCK
        )
        runtime_hardware_ae = bool(
            vision_config and vision_config.enabled and getattr(vision_config, "auto_exposure", None) == "hardware"
        )
        if capture_config and capture_config.enabled:
            hub_config = CameraHubConfig(
                device_id=capture_config.camera_device,
                width=capture_config.width,
                height=capture_config.height,
                lock_exposure=(
                    persisted_lock_exposure and not runtime_hardware_ae
                    if hardware_vision_dir
                    else capture_config.lock_exposure
                ),
                exposure=(None if hardware_vision_dir else capture_config.exposure),
                lock_awb=capture_config.lock_awb,
            )
        else:
            hub_config = CameraHubConfig(
                device_id=vision_config.camera_device,
                width=vision_config.camera_width,
                height=vision_config.camera_height,
                lock_exposure=persisted_lock_exposure and not runtime_hardware_ae,
                exposure=None,
                lock_awb=False,
            )
        camera_hub = CameraHub(hub_config)
        app.state.camera_hub = camera_hub
        try:
            _start_hardware_owner(camera_hub, usb_startup_check, allow_unavailable=True)
        except DeviceBusy as exc:
            log.warning("Camera occupied; continuing without vision, capture, calibration, or physical play: %s", exc)
            camera_hub = None
        if camera_hub is not None and hardware_vision_state is not None:
            if camera_hub.controls_effective is not True:
                # Never mount geometry whose exposure policy was not successfully
                # established.  Leave the camera in native AE as the safe recovery
                # mode; a new calibration will publish a fresh coherent generation.
                from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_ON

                log.warning(
                    "Ignoring persisted geometry because camera control strategy %s was not verified",
                    hardware_vision_state.profile.strategy,
                )
                camera_hub.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
                hardware_vision_state = None
    app.state.camera_hub = camera_hub
    if camera_hub is not None and hardware_vision_state is not None:
        # Geometry and controls come from the same validated generation. This is
        # independent of CaptureService: vision-only deployments need the warp too.
        app.state.geometry = hardware_vision_state.geometry

    # LED service (optional — enabled when --led-serial-port is provided)
    led_config = getattr(settings, "_led_config", None)
    if led_config and led_config.enabled:
        from katrain.web.core.led_service import LedService

        led = LedService(led_config)
        app.state.led = led
        try:
            _start_hardware_owner(led, usb_startup_check)
        except DeviceBusy as exc:
            log.warning("LED occupied; continuing without LED guidance: %s", exc)
            app.state.led = None
        else:
            app.state.led = led
            app.state.led_last_activity = time.monotonic()
            app.state.led_failsafe_task = asyncio.create_task(_led_failsafe_loop(app))
            # 上次学到的引导亮度必须在**第一盏灯点亮之前**装回去 —— 晚一步就等于让用户先卡一手,
            # 那正是 09-24 那次故障(见 `_load_guidance_scale`)。
            app.state.led_glow_last_active_at = None
            _load_guidance_scale(app, log)
            log.info("LED service started (port=%s)", led_config.serial_port)
    else:
        app.state.led = None

    # Vision service (optional — enabled when --vision-model is provided)
    if vision_config and vision_config.enabled and camera_hub is not None:
        from katrain.vision.service import VisionService
        from katrain.vision.parallax_store import attach_parallax

        vision_config, parallax_level, parallax_message = attach_parallax(
            vision_config,
            hardware_vision_dir,
            hardware_vision_state.generation if hardware_vision_state is not None else None,
        )
        log.log(parallax_level, parallax_message)

        vision = VisionService(
            vision_config,
            frame_source=camera_hub,
            recovery_gate=app.state.hardware_recovery_gate,
            lighting_owner=app.state.led,
            lighting_disabled=not led_config or not led_config.enabled,
        )
        app.state.vision = vision
        app.state.vision_ws_clients = {}
        app.state.vision_move_queue = asyncio.Queue()
        app.state.vision_pump_wake = asyncio.Event()
        app.state.vision_pump_loop = asyncio.get_running_loop()
        set_notify = getattr(vision, "set_event_notify", None)
        if callable(set_notify):
            set_notify(lambda: _notify_vision_pump(app))
        vision.start()
        app.state.vision_pump_task = asyncio.create_task(_vision_event_pump(app))
        app.state.vision_poller_task = asyncio.create_task(_vision_move_poller(app))
        log.info("Vision service started (backend=%s)", vision_config.backend)
    else:
        app.state.vision = None

    # Physical-play orchestrator: drives game LEDs from authoritative state
    # (track kiosk-physical-play; requires vision, LED optional/degraded-tolerant)
    if app.state.vision is not None:
        from katrain.web.core.physical_play import PhysicalPlayConfig
        from katrain.web.core.physical_play_orchestrator import PhysicalPlayOrchestrator

        pp_config = getattr(settings, "_physical_play_config", None) or PhysicalPlayConfig()
        app.state.physical_play_config = pp_config
        app.state.physical_play = PhysicalPlayOrchestrator(
            config=pp_config,
            led=app.state.led,
            vision=app.state.vision,
            session_manager=manager,
            touch_led_activity=lambda: setattr(app.state, "led_last_activity", time.monotonic()),
        )

        from katrain.web.core.hint_gate import DefaultHintGate

        app.state.hint_gate = DefaultHintGate(pp_config.hint_engine)
        log.info("Physical-play orchestrator ready (hint_engine=%s)", pp_config.hint_engine)
    else:
        app.state.physical_play = None
        app.state.physical_play_config = None

    # Capture service consumes the shared CameraHub and only owns file output.
    if capture_config and capture_config.enabled and camera_hub is not None:
        from katrain.web.core.capture_service import CaptureService

        capture = CaptureService(capture_config, hub=camera_hub)
        app.state.capture = capture
        capture.start()
        app.state.capture = capture
        # P12: default "auto" = no-LED outer-corner per-move geometry (passive, zero LED for
        # geometry). "every-move" (LED fiducial, sub-pixel) is opt-in for high-quality TRAINING
        # capture; "off" disables. Select via --baipu-fiducial-mode or $KATRAIN_BAIPU_FIDUCIAL_MODE.
        # NOTE: real-hardware crowded-board accuracy of "auto" is gated by P12 Task 9 (待硬件).
        from katrain.web.core.baipu_capture import resolve_baipu_collect, resolve_fiducial_mode

        app.state.baipu_fiducial_mode = resolve_fiducial_mode(
            getattr(settings, "_baipu_fiducial_mode", None), os.getenv("KATRAIN_BAIPU_FIDUCIAL_MODE")
        )
        app.state.baipu_drift_threshold_cells = getattr(settings, "baipu_drift_threshold_cells", 0.15)
        # 上线版摆谱不拍照(Fan 2026-09-14)。采集服务在这里总是起的(几何标定要它),
        # 拍不拍由这个开关单独决定,默认关。采 YOLO 训练数据时给 --baipu-collect。
        app.state.baipu_collect = resolve_baipu_collect(
            getattr(settings, "_baipu_collect", None), os.getenv("KATRAIN_BAIPU_COLLECT")
        )
        log.info(
            "Capture service started (camera=%s, baipu_collect=%s)",
            capture_config.camera_device,
            app.state.baipu_collect,
        )
    else:
        app.state.capture = None
        app.state.baipu_collect = False

    # Calibration service needs only the camera: confirm-existing/promote and drift monitoring
    # run without an LED (no-LED geometry is a supported primary path). LED is required only for
    # a full LED-anchor RE-calibration (start() guards that).
    if app.state.capture is not None:
        from katrain.web.core.geometry_calibration_service import GeometryCalibrationService

        persist_state = None
        if app.state.hardware_vision_store is not None:
            from katrain.web.core.hardware_vision_state import CameraProfile

            def persist_state(lock, strategy, before_publish):
                profile = CameraProfile(
                    camera_device=capture_config.camera_device,
                    width=capture_config.width,
                    height=capture_config.height,
                    strategy=strategy,
                )
                app.state.hardware_vision_store.commit(lock, profile, before_publish=before_publish)

        def promote_geometry(lock):
            # Runtime/UI geometry-only notification. GeometryCalibrationService invokes
            # this only after durably publishing geometry and verified manual exposure.
            app.state.geometry = lock
            vision_service = getattr(app.state, "vision", None)
            if vision_service is not None and hasattr(vision_service, "set_geometry"):
                vision_service.set_geometry(lock)

        def invalidate_geometry():
            # Drift mid-session (board/camera bumped): drop the stale warp so recognition_ready
            # falls and physical surfaces stop judging on a wrong grid until re-calibration.
            _set_bound_local_geometry_pause(app, True)
            app.state.geometry = None
            vision_service = getattr(app.state, "vision", None)
            if vision_service is not None and hasattr(vision_service, "set_geometry"):
                vision_service.set_geometry(None)

        def suspend_vision():
            # For the duration of a calibration run, stop the RKNN worker's warp+CLAHE+detect
            # (~1 core) — it would otherwise recognise a board being re-locked, starving the
            # calibration compute + status poll + kiosk UI. Unlike invalidate_geometry this keeps
            # app.state.geometry as the fallback that resume_vision re-arms the worker with.
            _set_bound_local_geometry_pause(app, True)
            vision_service = getattr(app.state, "vision", None)
            if vision_service is not None and hasattr(vision_service, "set_geometry"):
                vision_service.set_geometry(None)

        def resume_vision():
            vision_service = getattr(app.state, "vision", None)
            if vision_service is not None and hasattr(vision_service, "set_geometry"):
                vision_service.set_geometry(app.state.geometry)

        def seed_guidance_brightness(score: float, scale: float) -> None:
            app.state.led_glow_settled = False
            app.state.led_glow_settled_score = float(score)
            app.state.led_consecutive_unusable = 0
            app.state.led_last_unusable_coord = None
            app.state.led_glow_last_active_at = time.time()
            _save_guidance_scale(app, scale, False, float(score), log)

        app.state.geometry_calibration = GeometryCalibrationService(
            led=app.state.led,
            capture=app.state.capture,
            save_path=None if persist_state is not None else Path("~/.katrain/geometry_lock.npz").expanduser(),
            persist_state=persist_state,
            initial_lock=app.state.geometry,
            on_success=promote_geometry,
            on_degraded=invalidate_geometry,
            on_suspend=suspend_vision,
            on_resume=resume_vision,
            drift_needed=lambda: _vision_needs_frames(app),
            restore_auto_exposure_on_success=runtime_hardware_ae,
            recovery_gate=app.state.hardware_recovery_gate,
            on_guidance_seeded=seed_guidance_brightness,
        )
    else:
        app.state.geometry_calibration = None

    # Push a persisted geometry lock into the vision worker at startup. Without this,
    # recognition silently lacks geometry after every server restart (the calibration
    # service already reports locked=true from the same file) until the user manually
    # recalibrates on the setup page.
    if app.state.geometry is not None and app.state.vision is not None:
        app.state.vision.set_geometry(app.state.geometry)

    # Platform manager for cross-platform online play (shared init)
    _init_platform_manager(app, manager, log)

    _attach_usb_hub_recovery(app, log)
    log.info("Board mode initialization complete")


def _prepare_usb_hub_recovery(app):
    import sys

    app.state.usb_hub_recovery = None
    app.state.hardware_recovery_gate = None
    if not (
        getattr(settings, "KATRAIN_USB_HUB_RECOVERY", False)
        and settings.KATRAIN_MODE == "board"
        and sys.platform == "linux"
    ):
        return None
    from katrain.vision.hardware_recovery_gate import HardwareRecoveryGate
    from katrain.web.core.usb_hub_recovery import UsbHubRecovery

    app.state.hardware_recovery_gate = HardwareRecoveryGate()
    state_path = "/var/lib/smartbox/usb-hub-recovery/state.json"
    return lambda: UsbHubRecovery.startup_allowed(state_path)


def _start_hardware_owner(owner, startup_check, **kwargs):
    if startup_check is not None:
        owner.set_usb_startup_check(startup_check)
    owner.start(**kwargs)


def _attach_usb_hub_recovery(app, log):
    gate = getattr(app.state, "hardware_recovery_gate", None)
    camera, led, vision = (getattr(app.state, name, None) for name in ("camera_hub", "led", "vision"))
    if gate is None or camera is None or led is None or vision is None:
        return
    from katrain.web.core.linux_usb_hub import LinuxUsbHub
    from katrain.web.core.usb_hub_recovery import UsbHubRecovery

    if (camera.config.device_id, led.config.serial_port) != ("/dev/smartbox-cam", "/dev/smartbox-led"):
        log.warning("USB hub recovery disabled: owners must use the verified smartbox aliases")
        return
    adapter = LinuxUsbHub()
    if not adapter.snapshot().valid:
        log.warning("USB hub recovery disabled: topology could not be verified")
        return
    loop = asyncio.get_running_loop()

    def retire_queues(timeout):
        import threading

        done = threading.Event()
        generation = gate.generation

        def clear():
            for queue in list(app.state.vision_ws_clients.values()) + [app.state.vision_move_queue]:
                if queue is not None:
                    retained = []
                    while not queue.empty():
                        item = queue.get_nowait()
                        if isinstance(item, tuple) and len(item) == 2 and item[0] >= generation:
                            retained.append(item)
                    for item in retained:
                        queue.put_nowait(item)
            done.set()

        loop.call_soon_threadsafe(clear)
        return done.wait(timeout)

    vision.set_usb_recovery_callback(retire_queues)
    recovery = UsbHubRecovery(adapter, camera, led, vision, gate, "/var/lib/smartbox/usb-hub-recovery/state.json")
    app.state.usb_hub_recovery = recovery
    camera.set_device_recovery(recovery)


def create_app(enable_engine=True, session_timeout=None, max_sessions=None):
    from katrain.web.api.v1.endpoints.auth import get_current_user, get_current_user_optional

    if session_timeout is None:
        session_timeout = settings.SESSION_TIMEOUT
    if max_sessions is None:
        max_sessions = settings.MAX_SESSIONS
    # Set logging levels for our application
    logging.getLogger("katrain_web").setLevel(logging.INFO)

    app = FastAPI(lifespan=lifespan)
    app.state.ranked_analysis_activity = RankedAnalysisActivity()
    app.state.membership_guard_active = settings.MEMBERSHIP_MODE != "legacy"

    class CompanionSeqConflictError(Exception):
        def __init__(self, current_game_id: str | None, current_seq: int, state: dict[str, Any]):
            self.current_game_id = current_game_id
            self.current_seq = current_seq
            self.state = state

    @app.exception_handler(CompanionSeqConflictError)
    async def companion_seq_conflict_to_409(request: Request, exc: CompanionSeqConflictError):
        return JSONResponse(
            status_code=409,
            content={
                "detail": "seq_conflict",
                "current_game_id": exc.current_game_id,
                "current_seq": exc.current_seq,
                "state": exc.state,
            },
        )

    def _parse_companion_sync_headers(http_request: Request) -> tuple[str | None, str | None, int | None]:
        client_id = http_request.headers.get("x-companion-client-id")
        if client_id is not None:
            client_id = client_id.strip() or None
        expected_game_id = http_request.headers.get("x-expected-game-id")
        if expected_game_id is not None:
            expected_game_id = expected_game_id.strip() or None
        raw_seq = http_request.headers.get("x-expected-seq")
        expected_seq: int | None = None
        if raw_seq is not None and raw_seq.strip():
            try:
                expected_seq = int(raw_seq.strip())
            except ValueError:
                raise HTTPException(status_code=400, detail="invalid X-Expected-Seq")
        return client_id, expected_game_id, expected_seq

    def _assert_companion_sync_locked(session, expected_game_id: str | None, expected_seq: int | None) -> None:
        if expected_game_id is None and expected_seq is None:
            return
        katrain_obj = getattr(session, "katrain", None)
        if katrain_obj is None:
            return
        ai_lock = getattr(katrain_obj, "ai_ladder_commit_lock", None)
        with (ai_lock if ai_lock is not None else nullcontext()):
            state = katrain_obj.get_state()
            current_game_id = state.get("game_id") if isinstance(state, dict) else None
            current_seq = (
                state.get("seq", getattr(katrain_obj, "state_seq", 0))
                if isinstance(state, dict)
                else getattr(katrain_obj, "state_seq", 0)
            )
            game_mismatch = expected_game_id is not None and current_game_id != expected_game_id
            seq_mismatch = expected_seq is not None and current_seq != expected_seq
            if game_mismatch or seq_mismatch:
                raise CompanionSeqConflictError(current_game_id, current_seq, state)

    @contextmanager
    def _companion_origin_scope(katrain_obj, client_id: str | None):
        scope = getattr(katrain_obj, "origin_client_scope", None)
        if callable(scope) and hasattr(katrain_obj, "_origin_client_tls"):
            with scope(client_id):
                yield
        else:
            yield

    async def _emit_game_finished_event(app, session, current_user, end, result: str | None) -> None:
        if end is not None and getattr(end, "_companion_report_emitted", False):
            return
        if end is not None:
            try:
                setattr(end, "_companion_report_emitted", True)
            except Exception:
                pass
        game = getattr(end, "game", None) or getattr(getattr(session, "katrain", None), "game", None)
        cn = getattr(game, "current_node", None) if game is not None else None
        moves_count = 0
        if cn is not None and hasattr(cn, "nodes_from_root"):
            try:
                moves_count = max(0, len(cn.nodes_from_root) - 1)
            except Exception:
                moves_count = 0
        board_size = None
        if game is not None and getattr(game, "board_size", None) is not None:
            try:
                board_size = list(game.board_size)
            except Exception:
                board_size = None
        user_id = getattr(current_user, "id", None) if current_user is not None else getattr(session, "user_id", None)
        payload = {
            "kind": "game_finished",
            "session_id": session.session_id,
            "game_id": getattr(game, "game_id", None) if game is not None else None,
            "user_id": user_id,
            "game_type": getattr(
                session, "game_type", getattr(getattr(session, "katrain", None), "game_type", "free")
            ),
            "result": result,
            "board_size": board_size,
            "moves_count": moves_count,
            "finished_at": time.time(),
        }
        await emit_companion_internal_event(app, "/api/internal/report-event", payload)

    @app.exception_handler(EndgameConflict)
    async def endgame_conflict_to_409(request: Request, exc: EndgameConflict):
        """r1:运行时的终局 / 提交判别没通过 → 409。端点自己接住的只有两种:认输与不带绑定的超时撞上 `already_ended`
        (200 空操作)。其余一律到这里 —— 没有它就是 500。"""
        detail = ENDGAME_CONFLICT_DETAIL.get(exc.reason, f"Endgame conflict: {exc.reason}")
        return JSONResponse(status_code=409, content={"detail": detail})

    @contextmanager
    def persistent_analysis_activity(current_user, session, kind: str, action: str):
        # 这套记账整个是**以 user_id 为键**的（`RankedAnalysisActivity` 在「同一用户的自由局
        # 分析租约」与「同一用户的升降级开局」之间做互斥）。游客没有 user_id，也就没有任何
        # 一端可以互斥 —— 未登录自由对弈在这里既不占租约也不需要占。不早退的话
        # `current_user.id` 会当场 AttributeError，把 401 换成 500（更难诊断，不是更安全）。
        if current_user is None:
            yield
            return
        activity = app.state.ranked_analysis_activity
        with activity.lock:
            guard_user_has_no_pending_ranked_game(app, current_user, action)
            activity.begin_background(current_user.id, session.session_id, kind)
            try:
                yield
                guard_user_has_no_pending_ranked_game(app, current_user, action)
            except Exception:
                activity.end_background(current_user.id, session.session_id, kind)
                raise

    def register_persistent_analysis(current_user, session, kind: str, action: str) -> None:
        if current_user is None:
            return  # 同上：没有 user_id 就没有这本账。
        activity = app.state.ranked_analysis_activity
        with activity.lock:
            guard_user_has_no_pending_ranked_game(app, current_user, action)
            activity.begin_background(current_user.id, session.session_id, kind)
            guard_user_has_no_pending_ranked_game(app, current_user, action)

    def session_owner_ids(session) -> set:
        """这局归谁。空集 = 无人认领（未登录直接开的单机局，三个 id 全是 None）。"""

        return {
            user_id
            for user_id in (
                getattr(session, "owner_user_id", None),
                getattr(session, "user_id", None),
                getattr(session, "player_b_id", None),
                getattr(session, "player_w_id", None),
            )
            if isinstance(user_id, int) and not isinstance(user_id, bool)
        }

    def guard_session_reader(session, current_user, action: str) -> None:
        """能不能读/操作这个会话。

        **无人认领的会话不设闸** —— 与 `guard_session_terminator` 同一口径，理由也同一条：
        没有主人就没有可越权的对象。这一支是自由对弈对游客开放的承重条：未登录用户
        `POST /api/session` 拿到的是一个三个 id 全 None 的匿名会话，它此前在这里被
        「`current_user is None` 一律 401」挡死，于是 `/api/new-game` 之后整条链
        （state / ws / move / undo / ai-move）没有一步走得通，屏上是一串裸的
        `Request failed 401: {"detail":"Not authenticated"}`。

        放开的**只是没有主人的那一类**：登录用户建的会话必带 `user_id`、多人局必带
        `player_*_id`，它们照旧要求「是这局的参与者」。匿名会话的 id 也不会从任何不鉴权的
        端点漏出去 —— `/api/v1/games/active/multiplayer` 只列 `player_b_id is not None` 的局
        （session.py `list_active_multiplayer_sessions`），匿名局按定义不在其中。

        升降级对弈不靠这条守：它的会话总是带 `user_id`（`/api/ladder/start-game` 只发给
        登录用户），而且另有 `guard_ai_ladder_ranked_*` 一族在更前面。
        """

        if session_owner_ids(session):
            if current_user is None:
                raise HTTPException(status_code=401, detail=f"Authentication required for {action}")
            if current_user.id not in session_owner_ids(session):
                raise HTTPException(status_code=403, detail=f"{action} is restricted to a session participant")
        if getattr(session.katrain, "local_confirmation_in_progress", False) and action not in {
            "confirm local move",
            "ready local game",
            "session state",
            "save SGF",
            "read config",
            "analysis progress",
            "get game report",
            "websocket",
        }:
            raise HTTPException(status_code=409, detail="Confirmation is in progress")

    def guard_session_terminator(session, current_user, action: str) -> None:
        """只有这局的参与者才能把它终结掉。

        `/api/resign` 与 `/api/timeout` 都会**记录终局结果、判出胜方、广播 `game_end`**,
        而胜方是从调用者反推的(`winner = 对手`)。在这条守卫之前,这两个端点只要求
        `get_current_user_optional` —— 也就是说**任何登录用户,只要拿到一个 session_id,
        就能把一局陌生人的活棋判负,并把胜利记进对手的账上**。而 session_id 不是秘密:
        `GET /api/v1/games/active/multiplayer` 至今不带鉴权,返回的正是全部在跑的 session_id。
        两条拼起来是一条完整的可利用链,不需要猜任何东西。

        允许集与 `guard_session_reader` 相同,但**语义不同**,所以是两个函数不是一个:
        读取放行的是「能看这局的人」,终结放行的是「这局是他的」。这两个集合今天恰好相等
        (观战通过独立的只读守卫放行),但它们没有理由永远相等,合并会让将来
        「放开观战」变成「放开认输」。

        **无人认领的会话不设闸**:未登录直接开的本地单机局三个 id 全是 None,没有可越权
        的对象;对它要求登录只会打死盒上离线玩法。跨平台局的对手是 `-1`(OGS/KGS 上的人
        没有 katrain 账号),它留在集合里不匹配任何真实用户,正确。
        """
        owner_ids = session_owner_ids(session)
        if owner_ids:
            if current_user is None:
                raise HTTPException(status_code=401, detail=f"Authentication required for {action}")
            if current_user.id not in owner_ids:
                raise HTTPException(status_code=403, detail=f"{action} is restricted to a player in this game")
        if getattr(session.katrain, "local_confirmation_in_progress", False):
            raise HTTPException(status_code=409, detail="Confirmation is in progress")

    def guard_session_viewer(session, current_user, action: str) -> None:
        """Authenticated users may watch public lobby games; mutations retain participant guards."""
        if current_user is not None and getattr(session, "game_type", None) in ("free", "pvp_lobby"):
            seats = (getattr(session, "player_b_id", None), getattr(session, "player_w_id", None))
            if all(type(seat) is int for seat in seats):
                return
        guard_session_reader(session, current_user, action)

    def session_state_for_read(session):
        from copy import deepcopy

        # Central rooms use their authoritative mirror. Local reads take a fresh
        # cursor/clock snapshot; response projection never replaces publication.
        if getattr(session, "game_type", None) == "pvp_lobby":
            state = deepcopy(session.last_state or {})
        else:
            with session.lock:
                state = session.katrain.get_state()
        from katrain.web.core.paid_analysis import legacy_analysis_allowed, strip_private_analysis

        if not legacy_analysis_allowed(runtime=session.katrain, app=app):
            state = strip_private_analysis(state)
        state["sockets_count"] = len(session.sockets)
        if not strict_box_sso_enabled():
            state["spectator_count"] = session.spectator_presence.count(
                (session.player_b_id, session.player_w_id), session.sockets
            )
        return state

    from katrain.web.core.box_sso import BoxSSOState, is_guest_user, strict_box_sso_enabled

    app.state.box_sso = BoxSSOState(settings.KATRAIN_BOX_SSO_BRIDGE_KEY_PATH)
    app.include_router(api_router, prefix="/api/v1")
    from katrain.web.api.pvp_spectator import create_pvp_spectator_router

    app.include_router(create_pvp_spectator_router(guard_session_viewer, session_state_for_read))
    add_catalog_cache_middleware(app)
    app.add_middleware(KifuHTTPTimingMiddleware, pool=kifu_db_engine.pool)
    # Board mode serves the kiosk-2d bundle (board-proxy API base, no three.js);
    # the full server serves the complete build. Both emit index.html + /assets,
    # so we point the SPA routes + root mount at the matching directory.
    static_dirname = "static-kiosk-2d" if settings.KATRAIN_MODE == "board" else "static"
    static_root = Path(__file__).resolve().parent / static_dirname
    assets_root = Path(__file__).resolve().parent.parent

    # Specific asset mounts first
    app.mount("/assets/img", StaticFiles(directory=assets_root / "img"), name="img")
    app.mount("/assets/fonts", StaticFiles(directory=assets_root / "fonts"), name="fonts")
    app.mount("/assets/sounds", StaticFiles(directory=assets_root / "sounds"), name="sounds")

    manager = SessionManager(
        session_timeout=session_timeout,
        max_sessions=max_sessions,
        enable_engine=enable_engine,
    )
    manager.membership_guard_active = app.state.membership_guard_active
    manager.public_account_resolver = lambda user_id: app.state.user_repo.get_user_by_id(user_id)
    app.state.session_manager = manager

    @app.get("/api/pvp/identity")
    async def box_pvp_identity(current_user: User = Depends(get_current_user)):
        from katrain.web.core.box_sso import strict_box_sso_enabled
        from katrain.web.core.pvp_box_bridge import PvpBoxAuthError, PvpBoxRemoteError

        if not strict_box_sso_enabled():
            raise HTTPException(status_code=404, detail="Not found")
        bridge = getattr(app.state, "pvp_box_bridge", None)
        if bridge is None:
            raise HTTPException(status_code=503, detail="Central lobby unavailable")
        try:
            return await bridge.identity(app.state.box_sso.active_generation, current_user.id)
        except PvpBoxAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except PvpBoxRemoteError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    def _on_session_removed(session):
        controller = getattr(session, "local_confirmation_controller", None)
        if controller is not None:
            controller.close()
        matchmaker = getattr(app.state, "matchmaker", None)
        if matchmaker is not None:
            matchmaker.release_users(
                *(user_id for user_id in (session.player_b_id, session.player_w_id) if user_id is not None),
                owner=session.session_id,
            )
        runtime = getattr(app.state, "pvp_lobby_bots", None)
        if runtime is not None:
            runtime.session_removed(session)

    manager.on_session_removed = _on_session_removed

    def _on_session_state(sid):
        try:
            session = manager.get_session(sid)
        except KeyError:
            return
        if session.game_ended and getattr(session, "bot_game", False) is not True:
            matchmaker = getattr(app.state, "matchmaker", None)
            if matchmaker is not None:
                matchmaker.release_users(
                    *(
                        user_id
                        for user_id in (session.player_b_id, session.player_w_id)
                        if user_id is not None and user_id > 0
                    ),
                    owner=session.session_id,
                )
        runtime = getattr(app.state, "pvp_lobby_bots", None)
        if manager._loop and runtime is not None:
            manager._loop.call_soon_threadsafe(runtime.notify_state, sid)

    manager.on_session_state = _on_session_state

    def guard_bot_mutation(session):
        if getattr(session, "bot_game", False) is True:
            raise HTTPException(status_code=403, detail="Action unavailable in a certified bot game")
        if getattr(session, "game_type", None) == "pvp_lobby":
            raise HTTPException(status_code=403, detail="Central PvP room controls this game")

    @app.post("/api/pvp/territory")
    async def lobby_territory(body: ToggleAnalysisRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.pvp_territory import analyze_lobby_territory, forward_lobby_territory

        session = _get_session_or_404(manager, body.session_id)
        if getattr(session, "game_type", None) == "pvp_lobby":
            guard_session_reader(session, current_user, "lobby territory")
            return await forward_lobby_territory(app, session, current_user)
        return await analyze_lobby_territory(app, session, current_user)

    @app.get("/health")
    async def health(request: Request):
        # Unversioned alias for /api/v1/health, kept because things outside this repo probe
        # it: the Playwright webServer readiness gate (playwright.config.ts) and the kiosk
        # devices' reachability check. It must forward the Request because the v1 handler
        # declares one; calling it bare raises TypeError and this route 500s while
        # /api/v1/health stays green. That asymmetry is what makes the breakage easy to miss.
        #
        # The v1 handler no longer *reads* the Request -- it did, for the xiangqi-ranked
        # metrics off `request.app.state`, until xiangqi ranked left this repo on
        # 2026-08-10. The parameter is now unused, so anyone tidying it away must fix this
        # call site in the same commit or re-break exactly the asymmetry described above.
        from katrain.web.api.v1.endpoints.health import health as health_v1

        return await health_v1(request)

    @app.post("/api/session")
    def create_session(current_user: User = Depends(get_current_user_optional), mode: str = "play"):
        try:
            katago_uuid = current_user.uuid if current_user else None
            guest = is_guest_user(current_user)
            if current_user is None:
                # Anonymous shells remain available for compatibility, but must not start
                # analysis that could later be harvested through an authenticated session.
                session = manager.create_session(skip_initial_analysis=True)
            elif guest:
                session = manager.create_session(katago_uuid=katago_uuid)
                if mode == "research":
                    session.mode = "research"
                session.owner_user_id = current_user.id
            else:
                with app.state.ranked_analysis_activity.lock:
                    guard_user_has_no_pending_ranked_game(app, current_user, "session analysis")
                    if mode == "research":
                        session = manager.create_research_session(user_id=current_user.id, katago_uuid=katago_uuid)
                    else:
                        session = manager.create_session(katago_uuid=katago_uuid, user_id=current_user.id)
                    app.state.ranked_analysis_activity.begin_background(current_user.id, session.session_id, "initial")
                    guard_user_has_no_pending_ranked_game(app, current_user, "session analysis")
                session.owner_user_id = current_user.id
        except HTTPException:
            raise
        except Exception as exc:
            logging.getLogger("katrain_web").error(f"API: create_session failed: {exc}")
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"session_id": session.session_id, "state": session.last_state, "mode": session.mode}

    @app.delete("/api/session/{session_id}")
    def delete_session(session_id: str, current_user: User = Depends(get_current_user_optional)):
        try:
            session = manager.get_session(session_id)
            guard_bot_mutation(session)
            guard_ai_ladder_ranked_session(session, "delete-session")
            # Ownership set = the research/play owner AND both multiplayer participants (R4-F7).
            owners = session_owner_ids(session)
            if owners and (current_user is None or current_user.id not in owners):
                raise HTTPException(status_code=403, detail="Not authorized")
            app.state.ranked_analysis_activity.end_session(session.session_id)
            manager.remove_session(session_id)
        except KeyError:
            pass  # Already gone, that's fine
        return {"status": "deleted"}

    @app.get("/api/state")
    async def get_state(session_id: str, current_user: User | None = Depends(get_current_user_optional)):
        try:
            session = manager.get_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Session not found") from exc
        guard_session_viewer(session, current_user, "session state")
        bridge = getattr(app.state, "pvp_box_bridge", None)
        if bridge is not None and getattr(session, "game_type", None) == "pvp_lobby":
            from katrain.web.core.pvp_box_bridge import PvpBoxAuthError, PvpBoxRemoteError

            vision_source = capture_box_source(session_id, session)
            try:
                if session.game_ended and isinstance(session.last_state, dict):
                    room = bridge.rooms.for_local(app.state.box_sso.active_generation, session_id)
                    if room is None:
                        raise PvpBoxAuthError("Room is no longer current")
                    bridge.check_user(room.generation, room.local_user_id)
                    return {"session_id": session_id, "state": session.last_state}
                payload = await bridge.fetch_state(app.state.box_sso.active_generation, session_id)
                payload["state"] = apply_pvp_box_state(session_id, payload["state"], source=vision_source)
                return payload
            except PvpBoxAuthError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            except PvpBoxRemoteError as exc:
                physical_play = getattr(app.state, "physical_play", None)
                vision = getattr(app.state, "vision", None)
                if physical_play is not None and box_source_is_current(vision_source):
                    physical_play.enter_remote_disconnected()
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    bridge.rooms.discard_local(session_id)
                    manager.remove_session(session_id)
                raise HTTPException(status_code=exc.response.status_code, detail=exc.response.text) from exc
        if not is_ai_ladder_ranked_session(session):
            guard_user_has_no_pending_ranked_game(app, current_user, "session state")
        state = session_state_for_read(session)
        if not is_ai_ladder_ranked_session(session):
            guard_user_has_no_pending_ranked_game(app, current_user, "session state")
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/local/ready")
    def local_ready(request: LocalReadyRequest, current_user: User = Depends(get_current_user_optional)):
        from katrain.web.core.local_confirmation import LocalConfirmationConflict, local_confirmation_for

        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "ready local game")
        try:
            local_confirmation_for(session).ready(
                request.expected_game_id, request.input, getattr(app.state, "vision", None)
            )
        except LocalConfirmationConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"session_id": session.session_id, "state": session.katrain.get_state()}

    @app.post("/api/local/confirm")
    async def confirm_local_move(
        http_request: Request,
        request: LocalConfirmRequest,
        current_user: User = Depends(get_current_user_optional),
    ):
        from katrain.web.core.local_confirmation import LocalConfirmationConflict, local_confirmation_for

        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "confirm local move")
        with session.lock:
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
        before = _terminal_of(session)

        def commit(coords, color):
            with persistent_analysis_activity(current_user, session, "move", "move analysis"):
                with _companion_origin_scope(session.katrain, origin_client_id):
                    session.katrain("play", coords, guard=True, expected_player=color)

        try:
            accepted = await local_confirmation_for(session).confirm(
                request, getattr(app.state, "vision", None), commit
            )
        except LocalConfirmationConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except EndgameConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        state = session.katrain.get_state()
        end = _new_terminal(session, before)
        if end is not None and not state.get("awaiting_count"):
            await _finish_ended_game(session, app, current_user, end)
            state = session.katrain.get_state()
        session.last_state = state
        if accepted:
            vision = getattr(app.state, "vision", None)
            orchestrator = getattr(app.state, "physical_play", None)
            orch_source = getattr(orchestrator, "binding_source", None) if orchestrator is not None else None
            orch_session_id = (
                getattr(orch_source, "session_id", getattr(orchestrator, "_session_id", request.session_id))
                if orch_source is not None
                else None
            )
            if (
                vision is not None
                and getattr(vision, "bound_session_id", None) == request.session_id
                and not (orch_source is not None and orch_session_id == request.session_id)
                and (
                    callable(getattr(vision, "publish_expected_from_stones", None))
                    or callable(getattr(vision, "set_expected_from_stones", None))
                )
            ):
                publish_current_expected(
                    vision,
                    request.session_id,
                    session,
                    capture_vision_source(vision, request.session_id, session),
                )
        return {"session_id": session.session_id, "accepted": accepted, "state": state}

    @app.post("/api/move")
    async def play_move(
        http_request: Request, request: MoveRequest, current_user: User = Depends(get_current_user_optional)
    ):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        if getattr(session.katrain, "game_type", None) == "pvp_local":
            guard_session_reader(session, current_user, "play move")
            raise HTTPException(status_code=409, detail="Local games require /api/local/confirm")
        is_vision_request = bool(request.source and request.source.startswith("vision_"))
        has_node_guard = request.expected_node_id is not None
        vision = getattr(app.state, "vision", None)
        gateway = getattr(app.state, "platform_gateway", None)
        from katrain.web.platforms.gateway import PlatformMoveRejectedError, is_platform_engine_session

        def _check_physical_or_node_guard(coords_list, *, is_pvp_lobby=False):
            if not (is_vision_request or has_node_guard):
                return request.expected_node_id, request.expected_color
            is_platform_or_engine = bool(
                gateway and (gateway.is_platform_game(request.session_id) or is_platform_engine_session(session))
            )
            fail_closed = is_platform_or_engine or is_pvp_lobby or is_ai_ladder_ranked_session(session)
            if coords_list is not None and is_vision_request:
                board_size = _session_board_size(session)
                col, gtp_row = int(coords_list[0]), int(coords_list[1])
                if not (0 <= col < board_size and 0 <= gtp_row < board_size):
                    raise HTTPException(status_code=400, detail="Move coordinates out of bounds")
                vr, vc = board_size - 1 - gtp_row, col
                move_player = _resolve_submission_player(session, request.expected_color)
                color_num = 1 if move_player == "B" else 2
                res = _validate_physical_submission(
                    app,
                    vision,
                    request.session_id,
                    session,
                    vr,
                    vc,
                    color_num,
                    expected_node_id=request.expected_node_id,
                    expected_color=request.expected_color,
                    fail_closed=fail_closed,
                    binding_epoch=request.binding_epoch,
                    expected_revision=request.expected_revision,
                    move_seq=int(request.observation_seq or 0),
                    require_observed=is_vision_request,
                    conflict_id=request.conflict_id,
                )
                if not res.ok:
                    raise HTTPException(status_code=409, detail=res.detail)
                effective_node_id = request.expected_node_id if request.expected_node_id is not None else res.node_id
                effective_color = request.expected_color or move_player
                return effective_node_id, effective_color
            elif has_node_guard or request.expected_color is not None:
                session_lock = getattr(session, "lock", None)
                lock = session_lock if session_lock is not None else nullcontext()
                katrain_obj = getattr(session, "katrain", None)
                ai_lock = getattr(katrain_obj, "ai_ladder_commit_lock", None)
                inner = ai_lock if ai_lock is not None else nullcontext()
                with lock, inner:
                    live_node_id, live_turn = _read_live_node_and_turn(session)
                    if request.expected_node_id is not None and (
                        live_node_id is None or live_node_id != request.expected_node_id
                    ):
                        raise HTTPException(status_code=409, detail="Game position changed; move is stale")
                    if (
                        request.expected_color is not None
                        and live_turn in ("B", "W")
                        and live_turn != request.expected_color
                    ):
                        raise HTTPException(status_code=409, detail="Move color does not match current turn")
                return request.expected_node_id, request.expected_color
            return request.expected_node_id, request.expected_color

        bridge = getattr(app.state, "pvp_box_bridge", None)
        if bridge is not None and getattr(session, "game_type", None) == "pvp_lobby":
            from katrain.web.core.pvp_box_bridge import PvpBoxAuthError, PvpBoxRemoteError

            guard_session_reader(session, current_user, "play move")
            try:
                coords = None if request.pass_move else list(request.coords) if request.coords is not None else None
                if coords is None and not request.pass_move:
                    raise HTTPException(status_code=400, detail="coords required unless pass_move is true")
                _check_physical_or_node_guard(coords, is_pvp_lobby=True)
                vision_source = capture_box_source(request.session_id, session)
                payload = await bridge.forward_move(
                    app.state.box_sso.active_generation, request.session_id, coords=coords
                )
                payload["state"] = apply_pvp_box_state(request.session_id, payload["state"], source=vision_source)
                manager.broadcast_to_session(request.session_id, {"type": "game_update", "state": payload["state"]})
                return payload
            except PvpBoxAuthError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            except PvpBoxRemoteError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except httpx.HTTPStatusError as exc:
                raise HTTPException(status_code=exc.response.status_code, detail=exc.response.text) from exc
        guard_ai_ladder_ranked_human_action(session, current_user, "play-move")
        await _guard_ai_ladder_cloud_active(app, session, current_user)
        tracks_auto_analysis = (
            not is_ai_ladder_ranked_session(session)
            and bool(getattr(session.katrain, "analysis_allowed", True))
            and getattr(session, "bot_game", False) is not True
        )
        if tracks_auto_analysis:
            # 这里从前还有一条独立的 `current_user is None -> 401 "Authentication required for
            # analyzed games"`。它只可能打到**无人认领**的会话（有主人的局 `guard_session_reader`
            # 自己就会 401），也就是说它挡的正是未登录自由对弈本身。自由对弈对游客开放之后
            # 它没有别的猎物了，删掉；归属判断只留一处，就是下面这条。
            guard_session_reader(session, current_user, "play move")

        # A completed engine session keeps its engine marker so retries remain
        # terminal, while its active platform context has already been removed.
        ended_engine_session = bool(
            gateway
            and is_platform_engine_session(session)
            and not gateway.is_platform_game(request.session_id)
            and session.katrain.game.end_result
        )

        # Skip turn validation for research sessions
        # Enforce Multiplayer Turns (only if this is a multiplayer session)
        if session.mode != "research" and (session.player_b_id is not None or session.player_w_id is not None):
            # This is a multiplayer game - require authentication and turn check
            if current_user is None:
                raise HTTPException(status_code=401, detail="Authentication required for multiplayer games")
            if ended_engine_session:
                guard_session_reader(session, current_user, "play move")
            else:
                state = session.katrain.get_state()
                next_player = state["player_to_move"]
                allowed_user_id = session.player_b_id if next_player == "B" else session.player_w_id
                if current_user.id != allowed_user_id:
                    raise HTTPException(status_code=403, detail="Not your turn")

        coords = None if request.pass_move else request.coords
        if coords is None and not request.pass_move:
            raise HTTPException(status_code=400, detail="coords required unless pass_move is true")

        effective_node_id, effective_color = _check_physical_or_node_guard(coords, is_pvp_lobby=False)

        # Route through platform gateway for cross-platform games
        # The active context is removed at engine-game termination, but this
        # session must still reach the gateway rather than fall through locally.
        if gateway and (gateway.is_platform_game(request.session_id) or is_platform_engine_session(session)):
            try:
                user_id = current_user.id if current_user else 0
                with persistent_analysis_activity(current_user, session, "move", "move analysis"):
                    if request.pass_move:
                        await _call_gateway_pass(
                            gateway,
                            request.session_id,
                            user_id,
                            expected_node_id=effective_node_id,
                            expected_color=effective_color,
                        )
                    else:
                        await _call_gateway_play(
                            gateway,
                            request.session_id,
                            coords[0],
                            coords[1],
                            user_id,
                            expected_node_id=effective_node_id,
                            expected_color=effective_color,
                        )
                    state = session.katrain.get_state()
                    session.last_state = state
                    return {"session_id": session.session_id, "state": state}
            except PlatformMoveRejectedError as e:
                if e.reason != "game_ended":
                    raise HTTPException(status_code=409, detail=str(e))
                # The submitted game has already ended. Return its authoritative
                # terminal state instead of presenting a retryable move failure.
                state = session.katrain.get_state()
                session.last_state = state
                await _record_platform_engine_game(session, app, current_user)
                return {"session_id": session.session_id, "state": state}

        analysis_context = (
            persistent_analysis_activity(current_user, session, "move", "move analysis")
            if tracks_auto_analysis
            else nullcontext()
        )
        with analysis_context:
            with session.lock:
                guard_ai_ladder_ranked_human_action(session, current_user, "play-move")
                _assert_companion_sync_locked(session, expected_game_id, expected_seq)
                if effective_node_id is not None or effective_color is not None:
                    with getattr(session.katrain, "ai_ladder_commit_lock", nullcontext()):
                        live_node_id, live_turn = _read_live_node_and_turn(session)
                        if effective_node_id is not None and (
                            live_node_id is None or live_node_id != effective_node_id
                        ):
                            raise HTTPException(status_code=409, detail="Game position changed; move is stale")
                        if effective_color is not None and live_turn in ("B", "W") and live_turn != effective_color:
                            raise HTTPException(status_code=409, detail="Move color does not match current turn")
                bot_player = None
                if getattr(session, "bot_game", False) is True:
                    if current_user is None:
                        raise HTTPException(status_code=401, detail="Authentication required for bot games")
                    if current_user.id == session.player_b_id:
                        bot_player = "B"
                    elif current_user.id == session.player_w_id:
                        bot_player = "W"
                    else:
                        raise HTTPException(status_code=403, detail="Not a bot game participant")
                    if session.katrain.game.current_node.next_player != bot_player:
                        raise HTTPException(status_code=403, detail="Not your turn")
                before = _terminal_of(session)
                # r1:非研究会话带 guard —— 这一手所在的局面线已结束 / 轮到 AI 就拒(409),双停第二手记终局事实。
                # 研究会话照旧打谱,不冻结。
                katrain = session.katrain
                with _companion_origin_scope(katrain, origin_client_id):
                    if getattr(session, "game_type", None) == "pvp_local" and not is_awaiting_count(katrain):
                        # The server owns the clock verdict. A move arriving after the deadline must
                        # not switch turns before `/api/timeout` can identify the player who expired.
                        cn = katrain.game.current_node
                        if katrain.clock_exhausted():
                            katrain(
                                "timeout",
                                expected_game_id=katrain.game.game_id,
                                expected_node_id=id(cn),
                                color=cn.next_player,
                            )
                        else:
                            katrain("play", None if coords is None else tuple(coords), guard=session.mode != "research")
                    else:
                        play_kwargs = {"guard": session.mode != "research"}
                        if bot_player is not None:
                            play_kwargs["expected_player"] = bot_player
                        katrain("play", None if coords is None else tuple(coords), **play_kwargs)
                end = _new_terminal(session, before)
                state = session.katrain.get_state()
                session.last_state = state
        # 自然终局(双停)不经过认输 / 数子 / 超时,在这里收尾:先补分出胜负,再落账(N22)。只收尾**这一手造出来的**终局(r1 M1)。
        # AI 线程下出双停第二手时走的是 `manager.on_game_ended`,两条路是同一个函数、会话内串行。
        # 收尾必须在 `analysis_context` 之外:`persistent_analysis_activity` 在 `activity.lock` 里 yield,那把锁不许跨 await。
        if end is not None and (
            not state.get("awaiting_count")
            or getattr(session, "bot_game", False) is True
            or getattr(session.katrain, "pvp_lobby_human_session", False) is True
        ):
            await _finish_ended_game(session, app, current_user, end)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/undo")
    def undo_move(
        http_request: Request, request: UndoRedoRequest, current_user: User | None = Depends(get_current_user_optional)
    ):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "undo")
        if session.mode == "play" and getattr(session.katrain, "game_type", "free") in ("rated", "ranked"):
            raise HTTPException(status_code=403, detail="undo not allowed in ranked games")
        guard_session_reader(session, current_user, "undo")
        _guard_platform_game_board_mutation(app, request.session_id)
        register_persistent_analysis(current_user, session, "undo", "undo analysis")
        _guard_engine_move_pending(app, request.session_id)
        with session.lock:
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
            with _companion_origin_scope(session.katrain, origin_client_id):
                session.katrain("undo", request.n_times)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/redo")
    def redo_move(
        http_request: Request, request: UndoRedoRequest, current_user: User | None = Depends(get_current_user_optional)
    ):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "redo")
        if session.mode == "play" and getattr(session.katrain, "game_type", "free") in ("rated", "ranked"):
            raise HTTPException(status_code=403, detail="redo not allowed in ranked games")
        guard_session_reader(session, current_user, "redo")
        _guard_platform_game_board_mutation(app, request.session_id)
        register_persistent_analysis(current_user, session, "redo", "redo analysis")
        _guard_engine_move_pending(app, request.session_id)
        with session.lock:
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
            with _companion_origin_scope(session.katrain, origin_client_id):
                session.katrain("redo", request.n_times)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.get("/api/sgf/save")
    async def save_sgf(session_id: str, current_user: User = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, session_id)
        guard_session_reader(session, current_user, "save SGF")
        if getattr(session, "game_type", None) == "pvp_lobby":
            return await forward_box_pvp_action(session, current_user, "GET", "/api/sgf/save")
        if is_ai_ladder_ranked_session(session):
            guard_ai_ladder_ranked_owner(session, current_user, "save-sgf")
            await _guard_ai_ladder_cloud_active(app, session, current_user)
            if not getattr(session, "_recorded", False) or getattr(session, "ai_ladder_settlement_pending", False):
                raise HTTPException(status_code=403, detail="SGF is unavailable until ranked settlement completes")
        with session.lock:
            sgf = session.katrain.get_sgf()
        return {"sgf": sgf}

    @app.post("/api/sgf/load")
    def load_sgf(
        http_request: Request, request: LoadSGFRequest, current_user: User | None = Depends(get_current_user_optional)
    ):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "load-sgf")
        guard_session_reader(session, current_user, "load SGF")
        guard_user_has_no_pending_ranked_game(app, current_user, "SGF analysis")
        # 无人认领的会话可以灌 SGF（盒上离线摆谱、游客复盘都走这里），但**不给它做全盘扫描**:
        # `skip_analysis` 默认 False,一份 400 手的棋谱就是 400 次引擎查询,而这条路不需要
        # 任何凭据、也不占任何按 user 记账的租约 —— 谁都能无上限地点。落子那条路每手一次、
        # 有一局的上限,是另一回事。
        skip_analysis = request.skip_analysis or not session_owner_ids(session)
        if not skip_analysis:
            register_persistent_analysis(current_user, session, "load-sgf", "SGF analysis")
        with session.lock, _vision_game_replacement(app, session):
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
            with _companion_origin_scope(session.katrain, origin_client_id):
                session.katrain("load_sgf", request.sgf, skip_initial_analysis=skip_analysis)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/new-game")
    def new_game(
        http_request: Request, request: NewGameRequest, current_user: User | None = Depends(get_current_user_optional)
    ):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "new-game")
        guard_session_reader(session, current_user, "new game")
        _guard_platform_game_board_mutation(app, request.session_id)
        # Task 4: validate the rung BEFORE touching the session, so an out-of-range value
        # 422s cleanly instead of partially mutating game state.
        if request.ladder_rung is not None:
            from katrain.core.ladder import resolve_available_rung

            try:
                resolve_available_rung(request.ladder_rung)
            except (ValueError, TypeError):
                raise HTTPException(status_code=422, detail=f"invalid ladder_rung: {request.ladder_rung}")

        app.state.ranked_analysis_activity.end_session(session.session_id)
        with persistent_analysis_activity(current_user, session, "new-game", "new game analysis"):
            with session.lock, _vision_game_replacement(app, session):
                _assert_companion_sync_locked(session, expected_game_id, expected_seq)
                session.game_ended = False
                # A new game is starting: clear the "already recorded" guard from any
                # previous game on this (possibly reused) session so it becomes recordable again.
                session._recorded = False
                # This endpoint carries no game_type, so the game it starts is a free one.
                # Leaving the previous game's type on the session is how a casual game
                # played right after a 升降级对弈 game would keep forbidding analysis and
                # undo. `_do_new_game` resets its own copy the same way.
                session.game_type = "free"
                if request.players:
                    for bw, p in request.players.items():
                        session.katrain(
                            "update_player",
                            bw=bw,
                            player_type=p.player_type,
                            player_subtype=p.player_subtype,
                            name=p.name,
                        )
                        if p.name:
                            session.katrain.game.root.set_property("P" + bw, p.name)
                if request.clear_cache:
                    session.katrain.engine.on_new_game()

                with _companion_origin_scope(session.katrain, origin_client_id):
                    session.katrain(
                        "new_game",
                        size=request.size,
                        handicap=request.handicap,
                        komi=request.komi,
                        rules=request.rules,
                        ladder_rung=request.ladder_rung,
                    )
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/game/setup")
    def game_setup(
        http_request: Request,
        request: GameSettingsRequest,
        current_user: User | None = Depends(get_current_user_optional),
    ):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "game-setup")
        guard_session_reader(session, current_user, "game setup")
        app.state.ranked_analysis_activity.end_session(session.session_id)
        register_persistent_analysis(current_user, session, "game-setup", "game setup analysis")
        mode = request.mode
        settings = request.settings
        with session.lock, _vision_game_replacement(app, session):
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
            session.game_ended = False
            # A (re)configured game is starting: clear the "already recorded" guard from
            # any previous game on this (possibly reused) session so it becomes recordable again.
            session._recorded = False
            # Update players
            players = settings.get("players")
            if players:
                for bw, p in players.items():
                    session.katrain(
                        "update_player",
                        bw=bw,
                        player_type=p["player_type"],
                        player_subtype=p["player_subtype"],
                        name=p.get("name"),
                    )
                    if p.get("name"):
                        session.katrain.game.root.set_property("P" + bw, p["name"])

            with _companion_origin_scope(session.katrain, origin_client_id):
                if mode == "newgame" or mode == "setupposition":
                    if settings.get("clear_cache"):
                        session.katrain.engine.on_new_game()
                    session.katrain(
                        "new_game", size=settings.get("size"), handicap=settings.get("handicap"), komi=settings.get("komi")
                    )
                    if mode == "setupposition":
                        session.katrain(
                            "selfplay_setup",
                            until_move=settings.get("setup_move"),
                            target_b_advantage=settings.get("setup_advantage"),
                        )
                elif mode == "editgame":
                    session.katrain(
                        "_do_edit_game",
                        size=settings.get("size"),
                        handicap=settings.get("handicap"),
                        komi=settings.get("komi"),
                        rules=settings.get("rules"),
                    )
                elif mode in ("free", "ranked"):
                    # Kiosk human-vs-AI game setup
                    color = settings.get("color", "black")
                    # fail-closed:下一行对**任何**不等于 "black" 的值都落到白。
                    # 不挡的话送个 "nigiri" 进来是 100% 坐白,而屏上说的是「猜先」。
                    if color not in ("black", "white"):
                        raise HTTPException(status_code=400, detail=f"unsupported color: {color!r}")
                    human_bw = "B" if color == "black" else "W"
                    ai_bw = "W" if color == "black" else "B"
                    ai_strategy = settings.get("ai_strategy", "ai:default")
                    rank_slider = int(settings.get("rank", 14))  # 0-28 slider value

                    # Set human player name from logged-in user
                    human_name = current_user.username if current_user else ""
                    session.katrain(
                        "update_player",
                        bw=human_bw,
                        player_type="player:human",
                        player_subtype="player:human",
                        name=human_name,
                    )
                    session.katrain("update_player", bw=ai_bw, player_type="player:ai", player_subtype=ai_strategy)

                    # Store game_type on session for auto-save at game end
                    session.game_type = mode

                    if ai_strategy == "ai:human":
                        session.katrain.update_config(f"ai/ai:human/human_kyu_rank", 20 - rank_slider)
                    else:
                        session.katrain.update_config(f"ai/{ai_strategy}/kyu_rank", rank_slider - 19)

                    time_enabled = settings.get("time_enabled", False)
                    if time_enabled:
                        session.katrain.update_config("timer/main_time", settings.get("main_time", 0))
                        session.katrain.update_config("timer/byo_length", settings.get("byo_length", 30))
                        session.katrain.update_config("timer/byo_periods", settings.get("byo_periods", 3))
                        session.katrain.update_config("timer/paused", False)
                    else:
                        session.katrain.update_config("timer/main_time", 0)
                        session.katrain.update_config("timer/byo_length", 0)
                        session.katrain.update_config("timer/paused", True)

                    handicap, komi, rules = _kiosk_game_terms(settings, 6.5, "japanese")
                    session.katrain(
                        "new_game",
                        size=settings.get("board_size", 19),
                        handicap=handicap,
                        komi=komi,
                        rules=rules,
                        game_type=mode,  # R3/R5: rated/ranked games forbid analysis (anti-cheat)
                    )

                elif mode == "pvp_local":
                    # Two humans face-to-face on one kiosk. Explicitly force BOTH seats to
                    # player:human — reset_players preserves prior player_type, so a session
                    # recycled from a previous AI game could leave a stale player:ai seat that
                    # would wrongly auto-trigger genmove after the first human (vision) move.
                    black_name = settings.get("black_name") or ""
                    white_name = settings.get("white_name") or ""
                    session.katrain(
                        "update_player",
                        bw="B",
                        player_type="player:human",
                        player_subtype="player:human",
                        name=black_name,
                    )
                    session.katrain(
                        "update_player",
                        bw="W",
                        player_type="player:human",
                        player_subtype="player:human",
                        name=white_name,
                    )
                    session.game_type = "pvp_local"

                    time_enabled = settings.get("time_enabled", False)
                    if time_enabled:
                        session.katrain.update_config("timer/main_time", settings.get("main_time", 0))
                        session.katrain.update_config("timer/byo_length", settings.get("byo_length", 30))
                        session.katrain.update_config("timer/byo_periods", settings.get("byo_periods", 3))
                        session.katrain.update_config("timer/paused", False)
                    else:
                        session.katrain.update_config("timer/main_time", 0)
                        session.katrain.update_config("timer/byo_length", 0)
                        session.katrain.update_config("timer/paused", True)

                    handicap, komi, rules = _kiosk_game_terms(settings, 7.5, "chinese")
                    session.katrain(
                        "new_game",
                        size=settings.get("board_size", 19),
                        handicap=handicap,
                        komi=komi,
                        rules=rules,
                        game_type="pvp_local",
                    )
                    if black_name:
                        session.katrain.game.root.set_property("PB", black_name)
                    if white_name:
                        session.katrain.game.root.set_property("PW", white_name)

            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/edit-game")
    def edit_game(
        http_request: Request, request: EditGameRequest, current_user: User | None = Depends(get_current_user_optional)
    ):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "edit-game")
        guard_session_reader(session, current_user, "edit game")
        _guard_platform_game_board_mutation(app, request.session_id)
        register_persistent_analysis(current_user, session, "edit-game", "edit game analysis")
        with session.lock:
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
            with _companion_origin_scope(session.katrain, origin_client_id):
                session.katrain(
                    "edit_game", size=request.size, handicap=request.handicap, komi=request.komi, rules=request.rules
                )
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/nav")
    def navigate(http_request: Request, request: NavRequest, current_user: User = Depends(get_current_user_optional)):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        _guard_engine_move_pending(app, request.session_id)
        gateway = getattr(app.state, "platform_gateway", None)
        is_platform_game = gateway and gateway.is_platform_game(request.session_id)
        is_native_multiplayer = not is_platform_game and (
            isinstance(session.player_b_id, int) or isinstance(session.player_w_id, int)
        )

        with session.lock:
            # A navigation request changes the authoritative current node. During any
            # active game that would turn the next move into a branch, so this is not
            # merely a kiosk-UI concern: every caller must wait for a terminal result.
            # Research sessions deliberately remain navigable while open.
            if session.mode == "play":
                if not getattr(session, "game_ended", False):
                    current_state = session.katrain.get_state()
                    session.game_ended = bool(current_state.get("end_result"))
                if not getattr(session, "game_ended", False):
                    raise HTTPException(status_code=409, detail="navigation disabled during active game")
            if is_native_multiplayer and current_user is None:
                raise HTTPException(status_code=401, detail="Authentication required for multiplayer navigation")

        # Anonymous sessions are created without initial analysis and remain usable for
        # legacy/plain navigation. Authenticated navigation retains the ranked-analysis
        # lease so an in-flight free-session analysis cannot race a ranked start.
        if current_user is None:
            with session.lock:
                _assert_companion_sync_locked(session, expected_game_id, expected_seq)
                with _companion_origin_scope(session.katrain, origin_client_id):
                    session.katrain("nav", request.node_id)
                state = session.katrain.get_state()
                session.last_state = state
        else:
            allowed_user_ids = {
                user_id
                for user_id in (session.user_id, session.player_b_id, session.player_w_id)
                if isinstance(user_id, int) and user_id > 0
            }
            if allowed_user_ids and current_user.id not in allowed_user_ids:
                raise HTTPException(status_code=403, detail="navigation is restricted to a session participant")
            with persistent_analysis_activity(current_user, session, "nav", "navigation analysis"):
                with session.lock:
                    _assert_companion_sync_locked(session, expected_game_id, expected_seq)
                    with _companion_origin_scope(session.katrain, origin_client_id):
                        session.katrain("nav", request.node_id)
                    state = session.katrain.get_state()
                    session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/ai-move")
    def ai_move(request: UndoRedoRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "ai-move")
        guard_session_reader(session, current_user, "AI move")
        # Unconditional (not just while pending): this path bypasses the Golaxy
        # genmove tunnel entirely and triggers local KataGo directly, which is never
        # valid for an engine-play game (review D5/Task 0 inventory).
        gateway = getattr(app.state, "platform_gateway", None)
        if gateway and gateway.is_engine_game(request.session_id):
            raise HTTPException(status_code=403, detail="ai-move not allowed for engine-play sessions")
        register_persistent_analysis(current_user, session, "ai-move", "AI move analysis")
        with session.lock:
            session.katrain("ai-move")
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    #: `GET /api/config` 允许读的配置前缀。
    #:
    #: 这个端点读的是**进程的整份 config**（`base_katrain.config("cat/key")` 支持任意两级键），
    #: 不是「这个会话的设置」—— 也就是说没有白名单时它能读出 `server/database_url` 与
    #: `contribute/username|password`。归属闸挡不住这一条：会话的主人本人问同样读得到。
    #: 所以这里是**白名单不是黑名单**：漏写一个黑名单条目 = 漏一个密钥，漏写一个白名单条目
    #: = 某个设置读不到（会被立刻发现）。今天唯一的调用方是 ZenMode 的 AI 设置对话框读 `ai/*`。
    READABLE_CONFIG_PREFIXES = ("ai", "trainer", "timer", "game", "ui_state")

    @app.get("/api/config")
    def get_config(session_id: str, setting: str, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, session_id)
        guard_session_reader(session, current_user, "read config")
        if setting.split("/", 1)[0] not in READABLE_CONFIG_PREFIXES:
            raise HTTPException(status_code=403, detail=f"config key is not readable: {setting}")
        # config is thread-safe enough for read
        value = session.katrain.config(setting)
        return {"setting": setting, "value": value}

    @app.post("/api/config")
    def update_config(request: ConfigUpdateRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "update-config")
        guard_session_reader(session, current_user, "update config")
        with session.lock:
            session.katrain.update_config(request.setting, request.value)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/config/bulk")
    def update_config_bulk(
        request: ConfigBulkUpdateRequest, current_user: User | None = Depends(get_current_user_optional)
    ):
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "update-config-bulk")
        guard_session_reader(session, current_user, "update config")
        with session.lock:
            for setting, value in request.updates.items():
                session.katrain.update_config(setting, value)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/player")
    def update_player(request: UpdatePlayerRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "update-player")
        guard_session_reader(session, current_user, "update player")
        with session.lock:
            session.katrain(
                "update_player",
                bw=request.bw,
                player_type=request.player_type,
                player_subtype=request.player_subtype,
                name=request.name,
            )
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/player/swap")
    def swap_players(request: ToggleAnalysisRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "swap-players")
        guard_session_reader(session, current_user, "swap players")
        with session.lock:
            session.katrain("swap_players")
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/analysis/continuous")
    def toggle_continuous_analysis(request: ToggleAnalysisRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "toggle continuous analysis")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "continuous-analysis")
        activity = app.state.ranked_analysis_activity
        with activity.lock:
            guard_user_has_no_pending_ranked_game(app, current_user, "continuous analysis")
            with session.lock:
                session.katrain.pondering = not session.katrain.pondering
                session.katrain.update_state()
                state = session.katrain.get_state()
                session.last_state = state
            if session.katrain.pondering:
                activity.begin_background(current_user.id, session.session_id, "continuous")
            else:
                activity.end_background(current_user.id, session.session_id, "continuous")
            guard_user_has_no_pending_ranked_game(app, current_user, "continuous analysis")
        return {"session_id": session.session_id, "state": state, "pondering": session.katrain.pondering}

    @app.post("/api/analysis/current")
    def analyze_current(request: ToggleAnalysisRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        """On-demand analysis of the current position (kiosk 领地/图表). Free games only —
        the interface chokepoint (ANALYSIS_ACTIONS) makes this a no-op in rated/ranked. The
        analysis itself streams back asynchronously over the game WebSocket, so this returns
        the current (possibly not-yet-analyzed) state immediately."""
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "analyze current")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "current-analysis")
        with persistent_analysis_activity(current_user, session, "current", "current analysis"):
            with session.lock:
                session.katrain("analyze_current")
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/analysis/extra")
    def analyze_extra(request: AnalyzeExtraRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "analyze extra")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "extra-analysis")
        with persistent_analysis_activity(current_user, session, "extra", "extra analysis"):
            with session.lock:
                kwargs = request.kwargs or {}
                session.katrain("analyze_extra", mode=request.mode, **kwargs)
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/analysis/show-pv")
    def show_pv(request: PVRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        guard_user_has_no_pending_ranked_game(app, current_user, "analysis PV")
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "show pv")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "show-analysis-pv")
        with session.lock:
            session.katrain("_do_show_pv", request.pv)
            state = session.katrain.get_state()
            session.last_state = state
        guard_user_has_no_pending_ranked_game(app, current_user, "analysis PV")
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/analysis/clear-pv")
    def clear_pv(request: ToggleAnalysisRequest, current_user: User = Depends(get_current_user)):
        guard_user_has_no_pending_ranked_game(app, current_user, "analysis PV")
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "clear pv")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "clear-analysis-pv")
        with session.lock:
            session.katrain("_do_clear_pv")
            state = session.katrain.get_state()
            session.last_state = state
        guard_user_has_no_pending_ranked_game(app, current_user, "analysis PV")
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/mode")
    def set_mode(request: ModeRequest, current_user: User | None = Depends(get_current_user_optional)):
        if request.mode != "play":
            if current_user is None:
                raise HTTPException(status_code=401, detail="Authentication required for analysis mode")
            guard_user_has_no_pending_ranked_game(app, current_user, "analysis mode")
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "set mode")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "set-mode")
        with session.lock:
            session.katrain.play_analyze_mode = request.mode
            session.katrain.update_state()
            state = session.katrain.get_state()
            session.last_state = state
        if request.mode != "play":
            guard_user_has_no_pending_ranked_game(app, current_user, "analysis mode")
        return {"session_id": session.session_id, "state": state, "mode": session.katrain.play_analyze_mode}

    @app.post("/api/nav/mistake")
    def find_mistake(request: FindMistakeRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "find mistake")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "find-mistake")
        _guard_engine_move_pending(app, request.session_id)
        with persistent_analysis_activity(current_user, session, "mistake", "mistake analysis"):
            with session.lock:
                session.katrain("find_mistake", fn=request.fn)
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/nav/branch")
    def switch_branch(request: SwitchBranchRequest, current_user: User = Depends(get_current_user)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "switch branch")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "switch-branch")
        _guard_engine_move_pending(app, request.session_id)
        with persistent_analysis_activity(current_user, session, "nav", "navigation analysis"):
            with session.lock:
                session.katrain("switch_branch", direction=request.direction)
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/analysis/tsumego")
    def tsumego_frame(request: TsumegoRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "tsumego frame")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "tsumego-analysis")
        with persistent_analysis_activity(current_user, session, "tsumego", "tsumego analysis"):
            with session.lock:
                session.katrain("tsumego_frame", ko=request.ko, margin=request.margin)
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/analysis/selfplay")
    def selfplay(request: SelfPlayRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "selfplay")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "selfplay-analysis")
        with persistent_analysis_activity(current_user, session, "selfplay", "selfplay analysis"):
            with session.lock:
                session.katrain(
                    "selfplay_setup", until_move=request.until_move, target_b_advantage=request.target_b_advantage
                )
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/analysis/region")
    def set_region(request: SelectBoxRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "set region")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "region-analysis")
        with persistent_analysis_activity(current_user, session, "region", "region analysis"):
            with session.lock:
                session.katrain("select_box", coords=request.coords)
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    def _enqueue_ladder_settlement_sync(
        app, current_user, snapshot, raw_result, session, *, reservation_key=None, game_record=None
    ):
        """Hand this board's settled ranked game to the sync queue for the cloud.

        Only on a node that HAS a queue (a board); a cloud server settles in place. The
        queue entry is keyed by game_id, so a retry — or a second settlement attempt
        after a crash — re-uses the same entry instead of submitting the game twice.
        Failure to enqueue must never undo a settlement that already happened locally:
        the rank moved, the ledger says so, and the worst case here is that the cloud
        learns about it later.
        """
        enqueue = getattr(app.state, "sync_enqueue_fn", None)
        if enqueue is None:
            return False
        try:
            from katrain.web.core.ai_ladder_sync import build_settlement_payload

            return (
                enqueue(
                    operation="settle_ai_ladder_ranked",
                    endpoint="/api/v1/ai-ladder/settlements",
                    method="POST",
                    payload=build_settlement_payload(
                        snapshot,
                        raw_result,
                        reservation_key=reservation_key,
                        game_record=game_record,
                        device_id=settings.DEVICE_ID,
                        engine_stalled=getattr(session.katrain, "last_ladder_error", False),
                    ),
                    user_id=str(current_user.id),
                    idempotency_key=f"ladder-settlement:{snapshot.game_id}",
                )
                is True
            )
        except Exception as exc:  # pragma: no cover - defensive
            logging.getLogger("katrain_web").error(f"Could not queue ranked settlement for sync: {exc}")
            return False

    async def _record_ai_game_locked(session, app, current_user, result, data_overrides=None):
        """Record a completed single-player/local game to user_games (remote-first via
        dispatcher, else local). source = play_local when both seats are human, else play_ai.

        Idempotent within a session: the natural (two-pass) game-end hook in `play_move`
        and the resign/count/timeout paths can all race to record the same finished game.
        Ranked AI games keep `_recorded` false until both the authoritative game row and
        ladder settlement succeed, so a transient settlement failure remains retryable."""
        if is_guest_user(current_user):
            return
        if getattr(session, "_recorded", False) is True:
            return
        try:
            from katrain.core.lang import rank_key

            game_type = getattr(session, "game_type", "free")
            sgf_content = session.katrain.get_sgf() if game_type != "ai_ladder_ranked" else None
            state = session.katrain.get_state()
            players_info = session.katrain.players_info

            # Determine player names
            player_black = players_info["B"].name or ""
            player_white = players_info["W"].name or ""
            # Local two-player names are optional. Filling the logged-in user into both human
            # seats would turn an unnamed game into a misleading same-name game.
            if current_user and game_type != "pvp_local":
                if players_info["B"].human and not player_black:
                    player_black = current_user.username
                if players_info["W"].human and not player_white:
                    player_white = current_user.username
            # Name the AI side. The rank is NOT folded into the name — it rides its own
            # field (see player_rank below), and the old `f"AI ({info.calculated_rank})"`
            # printed the raw integer: 6 kyu is -5 on KaTrain's scale, so review cards
            # read "AI (-5)".
            for bw, info in players_info.items():
                if info.ai:
                    name = info.name or "AI"
                    if bw == "B":
                        player_black = player_black or name
                    else:
                        player_white = player_white or name

            # Rank as a language-neutral "6k"/"3d" string; the UI localizes it to 级/段.
            # `calculated_rank` is an INT, which the isinstance(str) filter below silently
            # dropped — that is why white_rank was stored empty while the raw integer
            # leaked out through the player name. SGF-imported ranks stay free text
            # ("业5", "amateur 3 dan") and are passed through untouched.
            # Some session adapters omit the SGF rank attribute entirely, and test doubles
            # may synthesize attributes, so everything stays defensive.
            def player_rank(info):
                numeric = getattr(info, "calculated_rank", None)
                if isinstance(numeric, (int, float)) and not isinstance(numeric, bool):
                    label = rank_key(numeric)
                    if label:
                        return label
                for attribute in ("calculated_rank", "sgf_rank"):
                    value = getattr(info, attribute, None)
                    if isinstance(value, str) and value:
                        return value
                return ""

            black_rank = player_rank(players_info["B"])
            white_rank = player_rank(players_info["W"])

            board_size_val = state.get("board_size", [19, 19])
            board_size = board_size_val[0] if isinstance(board_size_val, (list, tuple)) else board_size_val
            move_count = len(state.get("history", []))
            komi = state.get("komi", 7.5)
            rules = state.get("ruleset", "chinese")

            from datetime import datetime

            game_date = datetime.now().strftime("%Y-%m-%d")

            source = "play_local" if (players_info["B"].human and players_info["W"].human) else "play_ai"

            data = {
                "sgf_content": sgf_content,
                "source": source,
                "player_black": player_black,
                "player_white": player_white,
                "black_rank": black_rank,
                "white_rank": white_rank,
                "result": result,
                "board_size": int(board_size),
                "rules": rules,
                "komi": komi,
                "move_count": move_count,
                "category": "game",
                "game_type": game_type,
                "game_date": game_date,
                # 这个用户坐哪一方:算得出就写,算不出就 None(见 models_db.UserGame.user_color)。
                "user_color": _user_seat(players_info, game_type),
            }

            # Platform engine sessions use placeholder player metadata; their
            # caller supplies the authoritative source and seat names.
            if data_overrides and game_type != "ai_ladder_ranked":
                data.update(data_overrides)

            if game_type == "ai_ladder_ranked":
                from katrain.web.core.ai_ladder_catalog import (
                    AiLadderSessionSnapshot,
                    frozen_recipe_identity,
                    result_for_user,
                    session_snapshot_from_pending,
                )

                snapshot = getattr(session, "ai_ladder_snapshot", None)
                if not isinstance(snapshot, AiLadderSessionSnapshot):
                    raise ValueError("missing authoritative ranked AI snapshot")
                if current_user is None or current_user.id != session.user_id or current_user.id != snapshot.user_id:
                    raise ValueError("ranked AI session owner mismatch")
                if snapshot.session_id != session.session_id or snapshot.game_type != game_type:
                    raise ValueError("ranked AI session identity mismatch")
                if getattr(session.katrain, "game_type", None) != game_type:
                    raise ValueError("ranked AI runtime game type mismatch")
                if getattr(session.katrain, "ladder_rung", None) != {"rung": snapshot.opponent.rung}:
                    raise ValueError("ranked AI runtime rung mismatch")
                if getattr(session, "ai_ladder_ai_subtype", None) != snapshot.ai_subtype:
                    raise ValueError("ranked AI subtype mismatch")
                validate_ai_ladder_ranked_players(snapshot, players_info)
                if getattr(session, "ai_ladder_runtime_identity", None) != snapshot.execution_identity:
                    raise ValueError("ranked AI runtime configuration mismatch")
                if (
                    frozen_recipe_identity(getattr(session.katrain, "frozen_ladder_recipe", None))
                    != snapshot.execution_identity
                ):
                    raise ValueError("ranked AI frozen recipe mismatch")
                config_identity = snapshot.opponent.config_snapshot.get("recipe_identity")
                if config_identity != snapshot.execution_identity:
                    raise ValueError("ranked AI snapshot configuration mismatch")
                pending = await run_sync_db(
                    app.state.ai_ladder_repo.get_pending_game,
                    current_user.id,
                    target=app.state.ai_ladder_repo,
                )
                if pending is None or session_snapshot_from_pending(pending) != snapshot:
                    raise ValueError("ranked AI persistent snapshot mismatch")

                # r1 m11:结果认这一局的终局事实,不认游标。今天升降级禁悔棋 / 禁导航,两者恒等 —— 所以这一行
                # **没有能在错实现下变红的用例**;守的是放开导航的那一天,落账不跟着游标漏。
                terminal = _terminal_of(session)
                actual_result = (
                    (terminal.result if terminal is not None else None)
                    or state.get("end_result")
                    or getattr(session.katrain.game, "end_result", None)
                )
                if not isinstance(actual_result, str) or not actual_result.strip():
                    raise ValueError("ranked AI game has no authoritative end result")
                data["result"] = actual_result

                if not getattr(app.state, "ai_ladder_authoritative", False):
                    raise RuntimeError("ranked AI settlement is unavailable on this node")

                lifecycle = await run_sync_db(
                    app.state.ai_ladder_repo.get_game_lifecycle,
                    user_id=current_user.id,
                    game_id=snapshot.game_id,
                    target=app.state.ai_ladder_repo,
                )
                ai_color = "W" if snapshot.user_color == "B" else "B"
                seat_names = {snapshot.user_color: current_user.username, ai_color: snapshot.opponent.rank_name}
                data["player_black"] = seat_names["B"]
                data["player_white"] = seat_names["W"]
                frozen_rules = getattr(lifecycle, "rules_snapshot", None)
                if frozen_rules is not None:
                    data["board_size"] = frozen_rules["board_size"]
                    data["rules"] = frozen_rules["rules"]
                    data["komi"] = frozen_rules["komi"]
                root = session.katrain.game.root
                for property_name, value in (
                    ("PB", data["player_black"]),
                    ("PW", data["player_white"]),
                    ("RE", data["result"]),
                    ("RU", data["rules"]),
                    ("SZ", data["board_size"]),
                    ("KM", data["komi"]),
                ):
                    root.set_property(property_name, value)
                data["sgf_content"] = session.katrain.get_sgf()
                if getattr(app.state, "remote_client", None) is not None:
                    data["origin_device_id"] = settings.DEVICE_ID
                if getattr(lifecycle, "game_id", None) == snapshot.game_id and hasattr(lifecycle, "origin_device_id"):
                    data["origin_device_id"] = lifecycle.origin_device_id
                terminal_result = result_for_user(data["result"], snapshot.user_color)
                engine_stalled = bool(getattr(session.katrain, "last_ladder_error", False))

                if getattr(lifecycle, "game_id", None) == snapshot.game_id and hasattr(lifecycle, "origin_device_id"):
                    # New lifecycle games commit their game record, ledger, profile and
                    # reservation release in one repository transaction.
                    await run_sync_db(
                        app.state.ai_ladder_repo.finalize_reserved_game,
                        user_id=current_user.id,
                        game_id=snapshot.game_id,
                        terminal_source="played_result",
                        result=terminal_result,
                        deciding_device_id=lifecycle.origin_device_id,
                        reservation_key=pending.get("reservation_key"),
                        game_record=data,
                        engine_stalled=engine_stalled,
                        target=app.state.ai_ladder_repo,
                    )
                    confirmed = await run_sync_db(
                        app.state.user_game_repo.get_authoritative_ai_ladder_ranked,
                        snapshot.game_id,
                        current_user.id,
                        target=app.state.user_game_repo,
                    )
                    if confirmed is None:
                        raise RuntimeError("authoritative ranked AI game row was not confirmed")
                elif (
                    getattr(lifecycle, "state", None) == "settled" and getattr(app.state, "remote_client", None) is None
                ):
                    # A remote /end won the terminal race. Its minimal resignation
                    # record is immutable; the late local callback is a successful no-op.
                    await run_sync_db(
                        app.state.ai_ladder_repo.clear_pending_game,
                        user_id=current_user.id,
                        game_id=snapshot.game_id,
                        target=app.state.ai_ladder_repo,
                    )
                    session.ai_ladder_settlement_pending = False
                    session._recorded = True
                    return
                elif getattr(lifecycle, "state", None) == "settled":
                    # On a board this is the optimistic local ledger from a previous
                    # callback. The cloud may still know nothing about it, so replay
                    # the durable outbox step using the pending reservation credential.
                    confirmed = await run_sync_db(
                        app.state.user_game_repo.get_authoritative_ai_ladder_ranked,
                        snapshot.game_id,
                        current_user.id,
                        target=app.state.user_game_repo,
                    )
                    if confirmed is None:
                        raise RuntimeError("local ranked AI game row was not confirmed")
                else:
                    # Legacy games predate account reservations. Preserve their old
                    # save-then-settle path for backward compatibility.
                    saved = await run_sync_db(
                        app.state.user_game_repo.create_ai_ladder_ranked,
                        user_id=current_user.id,
                        game_id=snapshot.game_id,
                        target=app.state.user_game_repo,
                        **data,
                    )
                    confirmed = await run_sync_db(
                        app.state.user_game_repo.get_authoritative_ai_ladder_ranked,
                        snapshot.game_id,
                        current_user.id,
                        target=app.state.user_game_repo,
                    )
                    if (
                        saved.get("id") != snapshot.game_id
                        or confirmed is None
                        or confirmed.get("game_type") != "ai_ladder_ranked"
                    ):
                        raise RuntimeError("authoritative ranked AI game row was not confirmed")
                    await run_sync_db(
                        app.state.ai_ladder_repo.mark_pending_game_saved,
                        user_id=current_user.id,
                        game_id=snapshot.game_id,
                        result=confirmed["result"],
                        target=app.state.ai_ladder_repo,
                    )
                    await run_sync_db(
                        app.state.ai_ladder_repo.settle_game,
                        user_id=current_user.id,
                        game_id=snapshot.game_id,
                        user_color=snapshot.user_color,
                        result=terminal_result,
                        game_type=game_type,
                        opponent=snapshot.opponent,
                        engine_stalled=engine_stalled,
                        target=app.state.ai_ladder_repo,
                    )
                reservation_key = pending.get("reservation_key")
                remote_client = getattr(app.state, "remote_client", None)
                if remote_client is not None and reservation_key:
                    try:
                        await remote_client.mark_ai_ladder_game_pending(snapshot.game_id, reservation_key)
                    except Exception as exc:
                        logging.getLogger("katrain_web").warning("Could not mark ranked game pending on cloud: %s", exc)
                game_record = {key: value for key, value in data.items() if key != "origin_device_id"}
                durable = True
                if remote_client is not None:
                    durable = await run_sync_db(
                        _enqueue_ladder_settlement_sync,
                        app,
                        current_user,
                        snapshot,
                        data["result"],
                        session,
                        reservation_key=reservation_key,
                        game_record=game_record,
                        target=app.state.ai_ladder_repo,
                    )
                if not durable:
                    session.ai_ladder_settlement_pending = True
                    return
                await run_sync_db(
                    app.state.ai_ladder_repo.clear_pending_game,
                    user_id=current_user.id,
                    game_id=snapshot.game_id,
                    target=app.state.ai_ladder_repo,
                )
                session.ai_ladder_settlement_pending = False
                session._recorded = True
                return

            # Non-ranked games have nothing to settle: the ladder branch above records and
            # settles under one guard and returns, so reaching here means no rank moves.
            dispatcher = getattr(app.state, "repository_dispatcher", None)
            if dispatcher is not None:
                await dispatcher.user_games_create(user_id=current_user.id, data=data)
            else:
                await run_sync_db(
                    app.state.user_game_repo.create,
                    user_id=current_user.id,
                    target=app.state.user_game_repo,
                    **data,
                )
            session._recorded = True
        except Exception as e:
            if getattr(session, "game_type", None) == "ai_ladder_ranked":
                session.ai_ladder_settlement_pending = True
                try:
                    snapshot = getattr(session, "ai_ladder_snapshot", None)
                    pending = await run_sync_db(
                        app.state.ai_ladder_repo.get_pending_game,
                        session.user_id,
                        target=app.state.ai_ladder_repo,
                    )
                    lifecycle = await run_sync_db(
                        app.state.ai_ladder_repo.get_game_lifecycle,
                        user_id=session.user_id,
                        game_id=snapshot.game_id,
                        target=app.state.ai_ladder_repo,
                    )
                    if (
                        pending is not None
                        and pending.get("game_saved")
                        and getattr(lifecycle, "state", None) == "active"
                    ):
                        await run_sync_db(
                            app.state.ai_ladder_repo.mark_pending_settlement,
                            user_id=session.user_id,
                            game_id=snapshot.game_id,
                            reservation_key=pending.get("reservation_key"),
                            origin_device_id=lifecycle.origin_device_id,
                            target=app.state.ai_ladder_repo,
                        )
                except Exception:
                    pass
            logging.getLogger("katrain_web").error(f"Failed to record game: {e}")

    async def _record_ai_game(session, app, current_user, result, data_overrides=None):
        record_lock = getattr(session, "record_game_lock", None)
        if not isinstance(record_lock, asyncio.Lock):
            record_lock = asyncio.Lock()
            session.record_game_lock = record_lock
        async with record_lock:
            await _record_ai_game_locked(session, app, current_user, result, data_overrides=data_overrides)

    globals()["_RECORD_FN"] = _record_ai_game

    @app.post("/api/resign")
    async def resign(
        http_request: Request, request: ResignRequest, current_user: User = Depends(get_current_user_optional)
    ):
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        try:
            session = manager.get_session(request.session_id)
        except KeyError:
            return _session_gone_reply(request.session_id)
        with session.lock:
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
        if getattr(session, "game_type", None) == "pvp_lobby":
            return await forward_box_pvp_action(session, current_user, "POST", "/api/resign", {"color": request.color})
        _require_multiplayer_participant(session, current_user)
        guard_session_terminator(session, current_user, "resign")
        local_pvp = getattr(session, "game_type", "free") == "pvp_local"
        if local_pvp and request.color is None:
            raise HTTPException(status_code=400, detail="color is required to resign a local two-player game")
        if not local_pvp and request.color is not None:
            raise HTTPException(status_code=400, detail="color is only accepted for local two-player games")
        ranked_ai = is_ai_ladder_ranked_session(session)
        if ranked_ai:
            guard_ai_ladder_ranked_owner(session, current_user, "resign")
            await _guard_ai_ladder_cloud_active(app, session, current_user)

        # For multiplayer games, record the result
        is_multiplayer = session.player_b_id is not None or session.player_w_id is not None
        # r1:这次认输有没有真的写出终局。撞上一局已经结束过的(退出框在终局上点「认输并退出」、galaxy 离页即认输、
        # 连点、平台远端认输成功而本地早已结束)是 200 空操作:返回真实局面,不落账、不广播。
        # **在所有分支之前**赋值 —— 平台局也会走到下面的多人局落账,只在某一支里赋值就是 UnboundLocalError → 500(评审 r1 M4)。
        wrote = True
        end = None

        # Route through platform gateway for cross-platform games
        gateway = getattr(app.state, "platform_gateway", None)
        from katrain.web.platforms.gateway import PlatformMoveRejectedError, is_platform_engine_session

        platform_game = bool(
            not ranked_ai
            and gateway
            and (gateway.is_platform_game(request.session_id) or is_platform_engine_session(session))
        )
        if getattr(session, "game_type", None) == "pvp_online":
            if not platform_game:
                raise HTTPException(status_code=409, detail="online game is no longer connected to its platform")
            try:
                await gateway.resign(request.session_id, current_user.id)
            except PlatformMoveRejectedError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            # A WebSocket send is not an OGS result. The platform event path
            # alone commits and records the terminal state.
            state = session.katrain.get_state()
            session.last_state = state
            return {"session_id": session.session_id, "state": state, "status": "pending"}
        if platform_game:
            before = _terminal_of(session)
            try:
                user_id = current_user.id if current_user else 0
                await gateway.resign(request.session_id, user_id)
            except PlatformMoveRejectedError as e:
                if e.reason != "game_ended":
                    raise HTTPException(status_code=409, detail=str(e))
                state = session.katrain.get_state()
                session.last_state = state
                return {"session_id": session.session_id, "state": state}
            except EndgameConflict as e:
                # 远端认输已经成功,网关落回本地(`_local_resign`)时撞上本地早已结束的局:按空操作处理。
                if e.reason != "already_ended":
                    raise
                wrote = False

        if not platform_game:
            with session.lock:
                _assert_companion_sync_locked(session, expected_game_id, expected_seq)
                before = _terminal_of(session)
                try:
                    with _companion_origin_scope(session.katrain, origin_client_id):
                        if ranked_ai:
                            snapshot = guard_ai_ladder_ranked_owner(session, current_user, "resign")
                            guard_ai_ladder_ranked_not_ended(session, "resign")
                            winner = "W" if snapshot.user_color == "B" else "B"
                            result = f"{winner}+R"
                            # r1:结果只经对局提交锁里的唯一写入口写(与 AI 提交、远端终局标记互斥)。
                            session.katrain._commit_end_state(result)
                            if hasattr(session.katrain, "_state"):
                                session.katrain._state["end_result"] = result
                            # This branch writes the result straight onto the tree instead of going
                            # through `session.katrain(...)`, so the `update_state` -> `_on_state`
                            # callback that normally sets `game_ended` never fires. Nothing else sets
                            # it on this path, and it is the only thing that stops the ranked heartbeat:
                            # without this line a resigned game goes on reporting a player at the board
                            # forever, the cloud reservation never becomes takeable, and the account is
                            # locked out of ranked play on every device it owns.
                            session.game_ended = True
                        else:
                            # N21:多人局按**请求者的座位**判负(`winner_id` 下面也是这么算的,两边必须一致);
                            # 单机局不传,交给 `_do_resign` 从座位推。
                            loser = None
                            if is_multiplayer and current_user is not None:
                                if current_user.id == session.player_b_id:
                                    loser = "B"
                                elif current_user.id == session.player_w_id:
                                    loser = "W"
                            if local_pvp:
                                loser = request.color
                            if loser is None:
                                session.katrain("resign")
                            else:
                                session.katrain("resign", loser)
                except EndgameConflict as e:
                    if e.reason != "already_ended":
                        raise
                    wrote = False
                end = _new_terminal(session, before) if wrote else None
                state = session.katrain.get_state()
                session.last_state = state
        else:
            end = _new_terminal(session, before) if wrote else None
            state = session.katrain.get_state()
            session.last_state = state

        if getattr(session, "bot_game", False) is True:
            if wrote:
                winner_id = session.player_w_id if current_user.id == session.player_b_id else session.player_b_id
                result = f"{'W' if winner_id == session.player_w_id else 'B'}+R"
                await app.state.pvp_lobby_bots.finish(session, reason="resign", result=result)
            return {"session_id": session.session_id, "state": state}

        # Record game result for multiplayer
        if is_multiplayer and current_user and wrote:
            winner_id = session.player_w_id if current_user.id == session.player_b_id else session.player_b_id
            result = f"{'W' if winner_id == session.player_w_id else 'B'}+R"
            if is_platform_engine_session(session):
                await _record_platform_engine_game(session, app, current_user)
            else:
                try:
                    if not _is_guest_participant(app, session):
                        app.state.game_repo.record_multiplayer_game(
                            sgf_content=session.katrain.get_sgf(),
                            result=result,
                            game_type=getattr(session, "game_type", "free"),
                            black_id=session.player_b_id,
                            white_id=session.player_w_id,
                        )
                except Exception as e:
                    logging.getLogger("katrain_web").error(f"Failed to record game result: {e}")

            # 广播**不在** try 里:它告诉对面「这局结束了」,而 try 守的是落账。
            # 两件事捆在一个 try 里时,落账一失败对面就永远收不到终局 —— 盒上
            # `app.state.game_repo` 恒为 None(`server.py` board 模式那一段),
            # 于是这条路上每一次认输/超时都会静默地把对面挂在「还在等你走」。
            # 数子(`_complete_count`)和退出(forfeit)两处本来就是这么写的,这里对齐。
            manager._schedule_broadcast(
                session,
                {"type": "game_end", "data": {"reason": "resign", "winner_id": winner_id, "result": result}},
            )
            await _emit_game_finished_event(app, session, current_user, end, result)
        elif not is_multiplayer and end is not None:
            await _finish_ended_game(session, app, current_user, end)
            state = session.katrain.get_state()
            session.last_state = state

        return {"session_id": session.session_id, "state": state}

    def _complete_count(session, app, current_user, node=None, *, record_multiplayer=True):
        """数子并结束对局,返回 `result`。单机 / 本地对局由调用方在放开 session.lock 之后经 `_finish_ended_game` 收尾;
        多人局在这里同步记录并广播。

        `node` 是开始数子时的那一手(`/api/count/request` 在 await 补分之前取);不给就数当前手。
        写入走 `_commit_end_state(result, node=node)`:它在对局提交锁里核「没被别人先结束、仍是当前手」,
        冲突抛 `EndgameConflict` → 409,**在多人局记录与广播之前**(r1 C2;多人局「对方接受数子」的路也因此不再覆盖结果)。
        """
        node = session.katrain.game.current_node if node is None else node
        terminal = _terminal_of(session)
        pending_free_two_pass = (
            getattr(session, "game_type", None) == "free"
            and (getattr(session, "multiplayer_degraded", False) or getattr(session, "bot_degraded", False))
            and terminal is not None
            and terminal.node is node
            and not getattr(node, "end_state", None)
        )
        awaiting_count = node is session.katrain.game.current_node and (
            is_awaiting_count(session.katrain) or pending_free_two_pass
        )
        if terminal is not None and terminal.node is node and not awaiting_count:
            # 非原子预检,只为说对原因:等分析的这几秒里这一局被认输 / 超时了,分数多半也没补上,
            # 不预检的话会先撞上下面的 400「分析没算出来」。真正的判别在 `_commit_end_state` 里。
            raise EndgameConflict("already_ended")
        score = node.score

        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "analysis_pending",
                    "message": "Analysis not available yet. Please wait for KataGo analysis to complete.",
                },
            )

        result, winner_color = _count_result(score)
        session.katrain._commit_end_state(result, node=node, fill_pending=awaiting_count)
        session.game_ended = True
        session.multiplayer_degraded = False
        session.katrain.pvp_lobby_awaiting_count = False
        session.katrain.pvp_lobby_degraded = False

        # Record multiplayer game result
        is_multiplayer = session.player_b_id is not None or session.player_w_id is not None
        if is_multiplayer:
            if not record_multiplayer:
                return result
            winner_id = session.player_b_id if winner_color == "B" else session.player_w_id
            try:
                if not _is_guest_participant(app, session):
                    app.state.game_repo.record_multiplayer_game(
                        sgf_content=session.katrain.get_sgf(),
                        result=result,
                        game_type=getattr(session, "game_type", "free"),
                        black_id=session.player_b_id,
                        white_id=session.player_w_id,
                    )
            except Exception as e:
                logging.getLogger("katrain_web").error(f"Failed to record count game result: {e}")

            manager._schedule_broadcast(
                session, {"type": "game_end", "data": {"reason": "count", "winner_id": winner_id, "result": result}}
            )
            return result

        return result

    async def _complete_ranked_count(session, app, current_user):
        """Ask the cloud privately, then commit only if this exact board position still exists."""
        with session.lock:
            game = session.katrain.game
            node = game.current_node
            awaiting = is_awaiting_count(session.katrain)
            trigger = "double_pass" if awaiting else "manual"
            snapshot = getattr(session, "ai_ladder_snapshot", None)
            key = getattr(session, "ai_ladder_reservation_key", None)
            if snapshot is None or not isinstance(key, str) or not key:
                raise HTTPException(status_code=409, detail="Ranked reservation is unavailable")
            sgf_content = session.katrain.get_sgf()
        remote = getattr(app.state, "remote_client", None)
        try:
            if remote is None:
                if not getattr(app.state, "ai_ladder_authoritative", False):
                    raise RuntimeError("ranked authority unavailable")
                decision = await adjudicate_ranked_position(
                    app,
                    user_id=current_user.id,
                    game_id=snapshot.game_id,
                    reservation_key=key,
                    sgf_content=sgf_content,
                    trigger=trigger,
                )
            else:
                decision = await remote.count_ai_ladder_game(snapshot.game_id, key, sgf_content, trigger)
            score = decision["score"]
            if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
                raise ValueError("invalid cloud score")
            result, _ = _count_result(score)
            if decision.get("result") != result:
                raise ValueError("inconsistent cloud result")
        except Exception as exc:
            logging.getLogger("katrain_web").warning("Ranked count unavailable: %s", exc)
            raise HTTPException(status_code=503, detail="Ranked adjudicator unavailable; retry counting") from exc
        await _guard_ai_ladder_cloud_active(app, session, current_user)
        with session.lock:
            guard_ai_ladder_ranked_human_action(session, current_user, "request-count")
            if session.katrain.game is not game:
                raise EndgameConflict("position_changed")
            before = _terminal_of(session)
            session.katrain._commit_end_state(result, node=node, fill_pending=awaiting)
            session.game_ended = True
            end = _new_terminal(session, before)
            state = session.katrain.get_state()
            session.last_state = state
        session.katrain.update_state()
        if end is not None:
            await _finish_ended_game(session, app, current_user, end)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state, "result": result}

    async def _score_two_pass_end(session, end):
        """双方各停一手结束、还没有胜负的局:补一次分析,按数子的格式写在**终局那一手**上。
        返回补上后的 `GameEnd`;没补(不是双停 / 不许分析 / 补不出分 / 被别人抢先)返回 None。

        升降级局不补(`analysis_allowed` 为假,interface 的 `ensure_current_score` 也不补),照旧记「无结论」;
        升降级怎么判目等 Fan 拍板(PRD §4 A12-R)。补的是 `end.node` 不是游标;写入走
        `_commit_end_state(…, fill_pending=True)`:等分析的这几秒里局面被换掉 / 终局被别人先补上,它在对局提交锁里拒绝,
        这里就放弃(r1 C4)。"""
        if session.katrain.game is not end.game or end.node.end_state:
            # 换了局 —— 下面的 `analysis_allowed` 就属于新局了(评审 r1 m8)—— 或者这一手已经有结果
            return None
        if not getattr(session.katrain, "analysis_allowed", False):
            return None
        score = await asyncio.to_thread(session.katrain.ensure_current_score, node=end.node)
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
            return None
        result, _ = _count_result(score)
        with session.lock:
            try:
                filled = session.katrain._commit_end_state(result, node=end.node, fill_pending=True)
            except EndgameConflict:
                return None
            session.game_ended = True
            session.multiplayer_degraded = False
            session.katrain.pvp_lobby_awaiting_count = False
            session.katrain.pvp_lobby_degraded = False
            session.last_state = session.katrain.get_state()
        session.katrain.update_state()  # 推给前端:结果从「终局」变成「黑+3.5」;在两把锁之外调
        return filled

    async def _finish_ended_game(session, app, current_user, end):
        """对局结束后的收尾 —— 人发出的四个请求(`/api/move` 双停、认输、超时、数子)与 AI 后台线程
        (`manager.on_game_ended`)共用这一个函数(N22;prd §6.0 第 1 条的唯一入口)。

        `end` 必填、不给默认值:调用方捕获的终局事实(请求路径是「本次请求造出来的」,AI 线程是「这条线程写出来的」)。
        按它落账,不看游标 —— 补分的几秒里人点「上一手」、开新局,都不影响记的是哪一局哪一手(r1 C4)。
        顺序是承重的:**先补分,再落账**。`_record_ai_game` 落过一次就置 `_recorded`,之后补出的分数进不了账;
        所以两条路在 `end_game_lock` 下串行,且都先走补分。
        多人局 / 跨平台局在各自端点里落账并广播 `game_end`,不走这里 —— 合并跨平台 N13 时,星阵人机局在下面这条早退
        **之前**分流(见 Task 12「合并指引」)。研究模式里按出的双停不是「下完了一局」(PRD N22 验收 3)。
        游客局照样补分出胜负,只是不落账。"""
        if getattr(session, "bot_game", False) is True:
            await app.state.pvp_lobby_bots.finish_terminal(session, end)
            await _emit_game_finished_event(app, session, current_user, end, getattr(end, "result", None))
            return
        if session.player_b_id is not None or session.player_w_id is not None:
            if getattr(session, "game_type", "free") != "free":
                return
            lock = getattr(session, "end_game_lock", None)
            if not isinstance(lock, asyncio.Lock):
                lock = asyncio.Lock()
                session.end_game_lock = lock
            async with lock:
                if getattr(session, "_recorded_multiplayer", False) or session.katrain.game is not end.game:
                    return
                try:
                    filled = await _score_two_pass_end(session, end)
                except Exception:
                    logging.getLogger("katrain_web").exception("two-pass scoring failed for %s", session.session_id)
                    filled = None
                if filled is None:
                    terminal = _terminal_of(session)
                    if terminal is not None and terminal.node is end.node and getattr(end.node, "end_state", None):
                        return
                    session.game_ended = False
                    session.multiplayer_degraded = True
                    session.katrain.pvp_lobby_degraded = True
                    session.katrain.pvp_lobby_awaiting_count = True
                    session.katrain.update_state()
                    return
                result = filled.result
                winner_id = session.player_b_id if result.startswith("B+") else session.player_w_id
                try:
                    if not _is_guest_participant(app, session):
                        app.state.game_repo.record_multiplayer_game(
                            sgf_content=session.katrain.get_sgf(),
                            result=result,
                            game_type="free",
                            black_id=session.player_b_id,
                            white_id=session.player_w_id,
                        )
                except Exception:
                    logging.getLogger("katrain_web").exception("two-pass recording failed for %s", session.session_id)
                session._recorded_multiplayer = True
                manager._schedule_broadcast(
                    session,
                    {"type": "game_end", "data": {"reason": "two_pass", "winner_id": winner_id, "result": result}},
                )
                await _emit_game_finished_event(app, session, current_user, end, result)
            return
        if getattr(session, "mode", "play") == "research":
            return
        if getattr(session, "game_type", None) == "ai_ladder_ranked" and is_awaiting_count(session.katrain):
            return
        lock = getattr(session, "end_game_lock", None)
        if not isinstance(lock, asyncio.Lock):
            lock = asyncio.Lock()
            session.end_game_lock = lock
        log = logging.getLogger("katrain_web")
        async with lock:
            if session.katrain.game is not end.game:
                log.warning(
                    "game-ended finish skipped for %s: the game was replaced before finishing", session.session_id
                )
                return
            filled = await _score_two_pass_end(session, end)
            if session.katrain.game is not end.game:
                # 等分析期间换了局:旧局的 SGF 已经不在会话上,落了就是把新局的空谱记成那一局
                log.warning("game-ended finish skipped for %s: the game was replaced while scoring", session.session_id)
                return
            terminal = getattr(end.game, "terminal", None)
            # 先到的那次收尾可能已经给同一手补过分(同一手、结果不同的 GameEnd)。另开分支后的终局(`node` 不同)
            # 是另一次收尾的事,这里不认。
            final = filled or (terminal if isinstance(terminal, GameEnd) and terminal.node is end.node else end)
            if current_user is not None and session.user_id is not None:
                await _record_ai_game(session, app, current_user, final.result)
            await _emit_game_finished_event(app, session, current_user, end, final.result)

    globals()["_FINISH_ENDED_GAME_FN"] = _finish_ended_game

    async def _on_game_ended_off_request(session, end):
        """AI 后台线程让对局结束时没有请求可取 `current_user`,按会话主人从库里取(盒上是本机影子用户)。"""
        user = None
        if session.user_id is not None:
            repo = getattr(app.state, "user_repo", None)
            user_dict = repo.get_user_by_id(session.user_id) if repo is not None else None
            user = User(**user_dict) if user_dict else None
        await _finish_ended_game(session, app, user, end)

    manager.on_game_ended = _on_game_ended_off_request

    def _ranked_territory_session(session_id: str, current_user):
        session = _get_session_or_404(manager, session_id)
        guard_session_reader(session, current_user, "territory")
        if not is_ai_ladder_ranked_session(session):
            raise HTTPException(status_code=403, detail="Territory is only available in a ranked game")
        snapshot = guard_ai_ladder_ranked_owner(session, current_user, "territory")
        guard_ai_ladder_ranked_not_ended(session, "territory")
        return session, snapshot

    @app.get("/api/ai-ladder/territory")
    async def ranked_territory_status(session_id: str, current_user: User = Depends(get_current_user_optional)):
        session, snapshot = _ranked_territory_session(session_id, current_user)
        await _guard_ai_ladder_cloud_active(app, session, current_user)
        remote = getattr(app.state, "remote_client", None)
        try:
            if remote is not None:
                return await remote.get_ai_ladder_territory(snapshot.game_id)
            if not getattr(app.state, "ai_ladder_authoritative", False):
                raise RuntimeError("ranked authority unavailable")
            return app.state.ai_ladder_repo.get_territory_status(user_id=current_user.id, game_id=snapshot.game_id)
        except HTTPException:
            raise
        except httpx.HTTPStatusError as exc:
            raise HTTPException(status_code=exc.response.status_code, detail="Ranked territory unavailable") from exc
        except Exception as exc:
            logging.getLogger("katrain_web").warning("Ranked territory status failed: %s", exc)
            raise HTTPException(status_code=503, detail="Ranked territory unavailable; retry") from exc

    @app.post("/api/ai-ladder/territory")
    async def ranked_territory_request(
        body: RankedTerritoryRequest, current_user: User = Depends(get_current_user_optional)
    ):
        session, snapshot = _ranked_territory_session(body.session_id, current_user)
        await _guard_ai_ladder_cloud_active(app, session, current_user)
        with session.lock:
            guard_ai_ladder_ranked_not_ended(session, "territory")
            game = session.katrain.game
            node = game.current_node
            sgf_content = session.katrain.get_sgf()
            reservation_key = getattr(session, "ai_ladder_reservation_key", None)
            if not isinstance(reservation_key, str) or not reservation_key:
                raise HTTPException(status_code=409, detail="Ranked reservation is unavailable")
        remote = getattr(app.state, "remote_client", None)
        try:
            if remote is not None:
                result = await remote.request_ai_ladder_territory(
                    snapshot.game_id, reservation_key, sgf_content, body.request_id
                )
            else:
                if not getattr(app.state, "ai_ladder_authoritative", False):
                    raise RuntimeError("ranked authority unavailable")
                result = await analyze_ranked_territory(
                    app,
                    user_id=current_user.id,
                    game_id=snapshot.game_id,
                    reservation_key=reservation_key,
                    sgf_content=sgf_content,
                    request_id=body.request_id,
                )
        except HTTPException:
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {403, 409, 422, 429}:
                try:
                    detail = exc.response.json().get("detail", "Ranked territory unavailable")
                except ValueError:
                    detail = "Ranked territory unavailable"
                raise HTTPException(status_code=exc.response.status_code, detail=detail) from exc
            logging.getLogger("katrain_web").warning("Ranked territory cloud rejected: %s", exc)
            raise HTTPException(status_code=503, detail="Ranked territory unavailable; retry") from exc
        except Exception as exc:
            logging.getLogger("katrain_web").warning("Ranked territory request failed: %s", exc)
            raise HTTPException(status_code=503, detail="Ranked territory unavailable; retry") from exc

        if not isinstance(result, dict) or not isinstance(result.get("remaining"), int):
            raise HTTPException(status_code=502, detail="Invalid ranked territory response")
        with session.lock:
            if (
                session.katrain.game is not game
                or game.current_node is not node
                or session.katrain.get_sgf() != sgf_content
                or getattr(session, "ai_ladder_remote_ended", False)
                or getattr(node, "end_state", None)
                or getattr(session, "_recorded", False)
            ):
                return {"remaining": result["remaining"], "stale": True}
        return {**result, "stale": False}

    @app.post("/api/count/request")
    async def request_count(
        http_request: Request, request: CountRequest, current_user: User = Depends(get_current_user_optional)
    ):
        """Request to end game by counting. For HvAI, completes immediately. For HvH, sends request to opponent."""
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "count")
        with session.lock:
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
        if getattr(session, "game_type", None) == "pvp_lobby":
            return await forward_box_pvp_action(
                session, current_user, "POST", "/api/count/request", request.model_dump(exclude={"session_id"})
            )
        _guard_online_platform_local_ending(session)
        guard_session_terminator(session, current_user, "request-count")
        guard_ai_ladder_ranked_human_action(session, current_user, "request-count")
        await _guard_ai_ladder_cloud_active(app, session, current_user)

        state = session.katrain.get_state()
        # Two passes in board mode deliberately pause at an explicit counting state. It bypasses
        # the manual-count move threshold and the placeholder end_result is not a final result.
        pending_free_two_pass = (
            getattr(session, "game_type", None) == "free"
            and (getattr(session, "multiplayer_degraded", False) or getattr(session, "bot_degraded", False))
            and _terminal_of(session) is not None
            and not getattr(session.katrain.game.current_node, "end_state", None)
        )
        if not state.get("awaiting_count") and not pending_free_two_pass:
            ranked_count = getattr(session, "game_type", None) == "ai_ladder_ranked"
            count_min_moves = 100 if ranked_count else state.get("count_min_moves")
            if count_min_moves is None:
                count_min_moves = session.katrain.config("game/count_min_moves", 100)
            move_count = len(state.get("history", [])) - (1 if ranked_count else 0)
            if move_count < count_min_moves:
                raise HTTPException(
                    status_code=400,
                    detail={"code": "below_min_moves", "message": f"Cannot count before {count_min_moves} moves"},
                )
            if state.get("end_result"):
                raise HTTPException(status_code=400, detail={"code": "game_over", "message": "Game is already over"})

        if getattr(session, "game_type", None) == "ai_ladder_ranked":
            return await _complete_ranked_count(session, app, current_user)

        is_multiplayer = session.player_b_id is not None or session.player_w_id is not None

        if getattr(session, "bot_game", False) is True:
            node = session.katrain.game.current_node
            try:
                await asyncio.to_thread(session.katrain.ensure_current_score, node=node)
            except Exception as exc:
                app.state.pvp_lobby_bots.mark_degraded(session)
                raise HTTPException(status_code=503, detail="Counting is temporarily unavailable; retry") from exc
            with session.lock:
                try:
                    result = _complete_count(session, app, current_user, node=node, record_multiplayer=False)
                except HTTPException:
                    app.state.pvp_lobby_bots.mark_degraded(session)
                    raise
                state = session.katrain.get_state()
                session.last_state = state
            await app.state.pvp_lobby_bots.finish(session, reason="count", result=result)
            return {"session_id": session.session_id, "state": state, "result": result}

        if is_multiplayer:
            # HvH: Check if user is a player
            if not current_user:
                raise HTTPException(status_code=401, detail="Authentication required")

            is_player = current_user.id in (session.player_b_id, session.player_w_id)
            if not is_player:
                raise HTTPException(status_code=403, detail="Only players can request count")

            # Check if there's already a pending request
            if session.pending_count_request is not None:
                # If same user requests again, ignore
                if session.pending_count_request == current_user.id:
                    return {"session_id": session.session_id, "status": "pending"}

                # If other player requests, treat as accept
                with session.lock:
                    _assert_companion_sync_locked(session, expected_game_id, expected_seq)
                    with _companion_origin_scope(session.katrain, origin_client_id):
                        result = _complete_count(session, app, current_user)
                    session.pending_count_request = None
                    session.pending_count_timestamp = None
                    state = session.katrain.get_state()
                    session.last_state = state
                return {"session_id": session.session_id, "state": state, "result": result}

            # Set pending request
            import time as time_module

            session.pending_count_request = current_user.id
            session.pending_count_timestamp = time_module.time()

            # Broadcast to opponent
            manager._schedule_broadcast(
                session,
                {
                    "type": "count_request",
                    "data": {"requester_id": current_user.id, "requester_name": current_user.username},
                },
            )

            return {"session_id": session.session_id, "status": "pending"}
        else:
            # HvAI / pvp_local: complete immediately
            # A12:当前手没有分数就先补一次分析再数。阻塞等待放线程里,不占事件循环;
            # 升降级局在 interface 里就不补,照旧走到 _complete_count 的 400。
            # r1 C2:数的是**这一局这一手** —— 在 await 之前取。等分析的这几秒里局面可能变(认输 / 悔棋 / 新开局),
            # 复核不在这里写,交给 `_complete_count` 里的 `_commit_end_state(result, node=node)` 在对局提交锁里原子地做。
            node = session.katrain.game.current_node
            await asyncio.to_thread(session.katrain.ensure_current_score, node=node)
            with session.lock:
                guard_ai_ladder_ranked_human_action(session, current_user, "request-count")
                _assert_companion_sync_locked(session, expected_game_id, expected_seq)
                before = _terminal_of(session)
                with _companion_origin_scope(session.katrain, origin_client_id):
                    result = _complete_count(session, app, current_user, node=node)
                end = _new_terminal(session, before)
                state = session.katrain.get_state()
                session.last_state = state
            if end is not None:
                await _finish_ended_game(session, app, current_user, end)
                state = session.katrain.get_state()
                session.last_state = state
            return {"session_id": session.session_id, "state": state, "result": result}

    @app.post("/api/count/respond")
    async def respond_count(
        http_request: Request, request: CountResponse, current_user: User = Depends(get_current_user)
    ):
        """Respond to a count request (HvH only). Accept or reject."""
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        session = _get_session_or_404(manager, request.session_id)
        if getattr(session, "game_type", None) == "pvp_lobby":
            return await forward_box_pvp_action(
                session, current_user, "POST", "/api/count/respond", {"accept": request.accept}
            )
        _guard_online_platform_local_ending(session)

        # Only for multiplayer games
        is_multiplayer = session.player_b_id is not None or session.player_w_id is not None
        if not is_multiplayer:
            raise HTTPException(status_code=400, detail="Not a multiplayer game")

        # Check if there's a pending request
        if session.pending_count_request is None:
            raise HTTPException(status_code=400, detail="No pending count request")

        # Verify user is the opponent (not the requester)
        if current_user.id == session.pending_count_request:
            raise HTTPException(status_code=400, detail="Cannot respond to your own request")

        # Verify user is a player
        is_player = current_user.id in (session.player_b_id, session.player_w_id)
        if not is_player:
            raise HTTPException(status_code=403, detail="Only players can respond to count")

        if request.accept:
            # Accept: complete the count
            with session.lock:
                _assert_companion_sync_locked(session, expected_game_id, expected_seq)
                with _companion_origin_scope(session.katrain, origin_client_id):
                    result = _complete_count(session, app, current_user)
                session.pending_count_request = None
                session.pending_count_timestamp = None
                state = session.katrain.get_state()
                session.last_state = state
            return {"session_id": session.session_id, "state": state, "result": result, "accepted": True}
        else:
            # Reject: clear request and notify
            session.pending_count_request = None
            session.pending_count_timestamp = None

            manager._schedule_broadcast(session, {"type": "count_rejected", "data": {"rejected_by": current_user.id}})

            return {"session_id": session.session_id, "accepted": False}

    @app.post("/api/timeout")
    async def timeout(
        http_request: Request, request: TimeoutRequest, current_user: User = Depends(get_current_user_optional)
    ):
        """End game due to timeout - current player loses on time.

        r1 C1:kiosk 带上期望的局 / 手 / 方,`_do_timeout` 在对局提交锁里核对轮次、用服务端时钟核实;核实不了一律拒绝(409),
        不判负。galaxy 的旧调用不带这三个字段,语义照旧(撞上已结束的局是 200 空操作)。"""
        origin_client_id, expected_game_id, expected_seq = _parse_companion_sync_headers(http_request)
        try:
            session = manager.get_session(request.session_id)
        except KeyError:
            return _session_gone_reply(request.session_id)
        if getattr(session, "game_type", None) == "pvp_lobby":
            return await forward_box_pvp_action(
                session, current_user, "POST", "/api/timeout", request.model_dump(exclude={"session_id"})
            )
        _require_multiplayer_participant(session, current_user)
        _guard_online_platform_local_ending(session)
        guard_session_terminator(session, current_user, "timeout")
        guard_ai_ladder_ranked_human_action(session, current_user, "timeout")
        await _guard_ai_ladder_cloud_active(app, session, current_user)

        # For multiplayer games, record the result
        is_multiplayer = session.player_b_id is not None or session.player_w_id is not None
        bound = request.expected_node_id is not None
        local_pvp = getattr(session, "game_type", None) == "pvp_local"
        bot_game = getattr(session, "bot_game", False) is True
        wrote = True
        with session.lock:
            guard_ai_ladder_ranked_human_action(session, current_user, "timeout")
            _assert_companion_sync_locked(session, expected_game_id, expected_seq)
            before = _terminal_of(session)
            try:
                katrain = session.katrain
                with _companion_origin_scope(katrain, origin_client_id):
                    if local_pvp and (is_awaiting_count(katrain) or katrain.game.current_node.end_state):
                        wrote = False
                    elif bound:
                        session.katrain(
                            "timeout",
                            expected_game_id=request.expected_game_id,
                            expected_node_id=request.expected_node_id,
                            color=request.color,
                        )
                    elif local_pvp or bot_game:
                        # Bind legacy requests to the server's current turn. Bot games
                        # must never use the unverified Galaxy timeout path.
                        cn = katrain.game.current_node
                        katrain(
                            "timeout",
                            expected_game_id=katrain.game.game_id,
                            expected_node_id=id(cn),
                            color=cn.next_player,
                        )
                    else:
                        session.katrain("timeout")
            except EndgameConflict as e:
                # 被拒前先刷新 last_state:随后的 GET /api/state 给出此刻的局面与计时基准,前端据此重同步。
                state = session.katrain.get_state()
                session.last_state = state
                if (local_pvp or bot_game) and e.reason == "clock_not_expired":
                    raise HTTPException(status_code=409, detail={"code": "time_not_expired", "state": state})
                if bound or e.reason != "already_ended":
                    raise
                wrote = False
            end = _new_terminal(session, before) if wrote else None
            state = session.katrain.get_state()
            session.last_state = state

        if bot_game:
            if wrote and end is not None:
                await app.state.pvp_lobby_bots.finish(session, reason="timeout", result=end.result)
            return {"session_id": session.session_id, "state": state}

        # Record game result for multiplayer
        if is_multiplayer and current_user and wrote:
            winner_id = session.player_w_id if current_user.id == session.player_b_id else session.player_b_id
            result = f"{'W' if winner_id == session.player_w_id else 'B'}+T"
            try:
                if not _is_guest_participant(app, session):
                    app.state.game_repo.record_multiplayer_game(
                        sgf_content=session.katrain.get_sgf(),
                        result=result,
                        game_type=getattr(session, "game_type", "free"),
                        black_id=session.player_b_id,
                        white_id=session.player_w_id,
                    )
            except Exception as e:
                logging.getLogger("katrain_web").error(f"Failed to record game result: {e}")

            # 广播**不在** try 里:它告诉对面「这局结束了」,而 try 守的是落账。
            # 两件事捆在一个 try 里时,落账一失败对面就永远收不到终局 —— 盒上
            # `app.state.game_repo` 恒为 None(`server.py` board 模式那一段),
            # 于是这条路上每一次认输/超时都会静默地把对面挂在「还在等你走」。
            # 数子(`_complete_count`)和退出(forfeit)两处本来就是这么写的,这里对齐。
            manager._schedule_broadcast(
                session,
                {"type": "game_end", "data": {"reason": "timeout", "winner_id": winner_id, "result": result}},
            )
            await _emit_game_finished_event(app, session, current_user, end, result)
        elif not is_multiplayer and end is not None:
            await _finish_ended_game(session, app, current_user, end)
            state = session.katrain.get_state()
            session.last_state = state

        return {"session_id": session.session_id, "state": state}

    @app.post("/api/multiplayer/leave")
    async def leave_multiplayer_game(request: ToggleAnalysisRequest, current_user: User = Depends(get_current_user)):
        """Leave a multiplayer game (counts as forfeit)"""
        session = _get_session_or_404(manager, request.session_id)
        _guard_online_platform_local_ending(session)

        is_multiplayer = session.player_b_id is not None or session.player_w_id is not None
        if not is_multiplayer:
            raise HTTPException(status_code=400, detail="Not a multiplayer game")

        # Check if user is a player
        is_player = current_user.id in (session.player_b_id, session.player_w_id)
        if not is_player:
            # Spectator leaving - just return
            return {"status": "left", "redirect": "/play/human"}

        # Player leaving = forfeit
        winner_id = session.player_w_id if current_user.id == session.player_b_id else session.player_b_id
        result = f"{'W' if winner_id == session.player_w_id else 'B'}+F"  # F for Forfeit

        if getattr(session, "bot_game", False) is True:
            with session.lock:
                session.katrain._commit_end_state(result)
                session.game_ended = True
                session.last_state = session.katrain.get_state()
            await app.state.pvp_lobby_bots.finish(session, reason="forfeit", result=result)
            return {"status": "forfeited", "redirect": "/play/human"}

        try:
            if not _is_guest_participant(app, session):
                app.state.game_repo.record_multiplayer_game(
                    sgf_content=session.katrain.get_sgf(),
                    result=result,
                    game_type=getattr(session, "game_type", "free"),
                    black_id=session.player_b_id,
                    white_id=session.player_w_id,
                )
        except Exception as e:
            logging.getLogger("katrain_web").error(f"Failed to record game forfeit: {e}")

        # Broadcast game end to all connected sockets
        manager._schedule_broadcast(
            session,
            {
                "type": "game_end",
                "data": {"reason": "forfeit", "winner_id": winner_id, "result": result, "leaver_id": current_user.id},
            },
        )

        # Clean up the session
        manager.remove_session(request.session_id)

        return {"status": "forfeited", "redirect": "/play/human"}

    @app.post("/api/timer/pause")
    def pause_timer(request: ToggleAnalysisRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "pause timer")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "pause-timer")
        with session.lock:
            session.katrain.timer_paused = not session.katrain.timer_paused
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state, "paused": session.katrain.timer_paused}

    @app.post("/api/rotate")
    def rotate(request: ToggleAnalysisRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "rotate")
        guard_bot_mutation(session)
        with session.lock:
            session.katrain("rotate")
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/node/delete")
    def delete_node(request: NavRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "delete node")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "delete-node")
        with session.lock:
            session.katrain("delete_node", node_id=request.node_id)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/node/prune")
    def prune_branch(request: NavRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "prune branch")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "prune-branch")
        with session.lock:
            session.katrain("prune_branch", node_id=request.node_id)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/node/make-main")
    def make_main_branch(request: NavRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "make main branch")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "make-main-branch")
        with session.lock:
            session.katrain("make_main_branch", node_id=request.node_id)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/node/toggle-collapse")
    def toggle_collapse(request: NavRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "toggle collapse")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "toggle-node-collapse")
        with session.lock:
            session.katrain("toggle_collapse", node_id=request.node_id)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/ui/toggle")
    def toggle_ui(request: UIToggleRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "toggle ui")
        guard_bot_mutation(session)
        analysis_toggles = getattr(
            session.katrain, "ANALYSIS_TOGGLES", frozenset({"eval", "hints", "ownership", "policy", "dots"})
        )
        if request.setting in analysis_toggles:
            if current_user is None:
                raise HTTPException(status_code=401, detail="Authentication required for analysis display")
            guard_user_has_no_pending_ranked_game(app, current_user, "analysis display")
        guard_ai_ladder_ranked_ui_toggle(session, request.setting)
        with session.lock:
            session.katrain("toggle_ui", setting=request.setting)
            state = session.katrain.get_state()
            session.last_state = state
        if request.setting in analysis_toggles:
            guard_user_has_no_pending_ranked_game(app, current_user, "analysis display")
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/language")
    def switch_language(request: LanguageRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "switch language")
        with session.lock:
            session.katrain("switch_lang", lang=request.lang)
            state = session.katrain.get_state()
            session.last_state = state
        return {
            "session_id": session.session_id,
            "state": state,
            "language": session.katrain.config("general/language"),
        }

    @app.get("/api/translations")
    def get_translations(lang: str):
        from katrain.core.lang import i18n

        # Switch language temporarily to get the catalog if needed,
        # but i18n.switch_lang is global.
        # However, the frontend will call this when it wants to refresh its labels.
        i18n.switch_lang(lang)
        catalog = getattr(i18n.ugettext.__self__, "_catalog", {})
        return {"lang": lang, "translations": catalog}

    @app.get("/api/ai-constants")
    def get_ai_constants():
        from katrain.core.constants import (
            AI_STRATEGIES_RECOMMENDED_ORDER,
            AI_OPTION_VALUES,
            AI_KEY_PROPERTIES,
            AI_CONFIG_DEFAULT,
        )

        # Convert range objects to lists for JSON serialization
        json_option_values = {}
        for k, v in AI_OPTION_VALUES.items():
            if isinstance(v, range):
                json_option_values[k] = list(v)
            elif isinstance(v, list):
                # Check for tuples inside list (value, label)
                new_list = []
                for item in v:
                    if isinstance(item, tuple):
                        new_list.append(list(item))
                    else:
                        new_list.append(item)
                json_option_values[k] = new_list
            else:
                json_option_values[k] = v

        # Default settings for each AI strategy
        strategy_defaults = {
            "ai:default": {},
            "ai:antimirror": {},
            "ai:handicap": {"automatic": True, "pda": 0},
            "ai:jigo": {"target_score": 0.5},
            "ai:scoreloss": {"strength": 0.2},
            "ai:policy": {"opening_moves": 24},
            "ai:simple": {
                "max_points_lost": 1.75,
                "settled_weight": 1.0,
                "opponent_fac": 0.5,
                "min_visits": 3,
                "attach_penalty": 1,
                "tenuki_penalty": 0.5,
            },
            "ai:p:weighted": {"weaken_fac": 0.5, "pick_override": 1.0, "lower_bound": 0.001},
            "ai:p:pick": {"pick_override": 0.95, "pick_n": 5, "pick_frac": 0.35},
            "ai:p:local": {"pick_override": 0.95, "stddev": 1.5, "pick_n": 15, "pick_frac": 0.0, "endgame": 0.5},
            "ai:p:tenuki": {"pick_override": 0.85, "stddev": 7.5, "pick_n": 5, "pick_frac": 0.4, "endgame": 0.45},
            "ai:p:influence": {
                "pick_override": 0.95,
                "pick_n": 5,
                "pick_frac": 0.3,
                "threshold": 3.5,
                "line_weight": 10,
                "endgame": 0.4,
            },
            "ai:p:territory": {
                "pick_override": 0.95,
                "pick_n": 5,
                "pick_frac": 0.3,
                "threshold": 3.5,
                "line_weight": 2,
                "endgame": 0.4,
            },
            "ai:p:rank": {"kyu_rank": -2},
            "ai:human": {"human_kyu_rank": 0, "modern_style": True},
            "ai:pro": {"pro_year": 2010, "modern_style": True},
            "ai:ladder": {},
        }

        return {
            "strategies": AI_STRATEGIES_RECOMMENDED_ORDER,
            "options": json_option_values,
            "key_properties": list(AI_KEY_PROPERTIES),
            "default_strategy": AI_CONFIG_DEFAULT,
            "strategy_defaults": strategy_defaults,
        }

    @app.get("/api/ladder-rungs")
    def get_ladder_rungs():
        from katrain.web.core.ai_ladder_catalog import catalog_projection

        return catalog_projection()

    @app.post("/api/ai/estimate-rank")
    def estimate_rank(request: RankEstimationRequest):
        from katrain.core.ai import ai_rank_estimation
        from katrain.core.lang import rank_label

        try:
            rank = ai_rank_estimation(request.strategy, request.settings)
            return {"rank": rank_label(rank)}
        except Exception as e:
            logging.getLogger("katrain_web").error(f"Rank estimation failed: {e}")
            return {"rank": "??"}

    @app.post("/api/theme")
    def switch_theme(request: ThemeRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "switch theme")
        with session.lock:
            session.katrain("switch_theme", theme=request.theme)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state, "theme": session.katrain.config("trainer/theme")}

    @app.post("/api/analysis/game")
    def analyze_game(request: GameAnalysisRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "analyze game")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "game-analysis")
        with persistent_analysis_activity(current_user, session, "game", "game analysis"):
            with session.lock:
                kwargs = {
                    "visits": request.visits,
                    "mistakes_only": request.mistakes_only,
                    "move_range": request.move_range,
                }
                # remove None values
                kwargs = {k: v for k, v in kwargs.items() if v is not None}
                session.katrain("game_analysis", **kwargs)
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.post("/api/analysis/scan")
    def analysis_scan(request: AnalysisScanRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "analysis scan")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "analysis-scan")
        with persistent_analysis_activity(current_user, session, "scan", "analysis scan"):
            with session.lock:
                session.katrain("analysis_scan", visits=request.visits or 500)
                state = session.katrain.get_state()
                session.last_state = state
        return {"session_id": session.session_id, "state": state}

    @app.get("/api/analysis/progress")
    def analysis_progress(session_id: str, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        guard_user_has_no_pending_ranked_game(app, current_user, "analysis progress")
        session = _get_session_or_404(manager, session_id)
        guard_session_reader(session, current_user, "analysis progress")
        guard_ai_ladder_ranked_session(session, "analysis-progress")
        with session.lock:
            progress = session.katrain._do_analysis_progress()
        guard_user_has_no_pending_ranked_game(app, current_user, "analysis progress")
        return {"session_id": session.session_id, **progress}

    @app.post("/api/analysis/report")
    def get_game_report(request: GameReportRequest, current_user: User = Depends(get_current_user)):
        from katrain.web.core.paid_analysis import require_legacy_analysis

        require_legacy_analysis(user=current_user, app=app)
        guard_user_has_no_pending_ranked_game(app, current_user, "analysis report")
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "get game report")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "analysis-report")
        with session.lock:
            report = session.katrain._do_game_report(depth_filter=request.depth_filter)
        guard_user_has_no_pending_ranked_game(app, current_user, "analysis report")
        return {"session_id": session.session_id, "report": report}

    @app.post("/api/mode/insert")
    def set_insert_mode(request: InsertModeRequest, current_user: User | None = Depends(get_current_user_optional)):
        session = _get_session_or_404(manager, request.session_id)
        guard_session_reader(session, current_user, "set insert mode")
        guard_bot_mutation(session)
        guard_ai_ladder_ranked_session(session, "insert-mode")
        with session.lock:
            session.katrain("insert_mode", mode=request.mode)
            state = session.katrain.get_state()
            session.last_state = state
        return {"session_id": session.session_id, "state": state}

    def capture_box_source(local_session_id, session):
        vision = getattr(app.state, "vision", None)
        generation = app.state.box_sso.active_generation
        room = app.state.pvp_box_bridge.rooms.for_local(generation, local_session_id)
        return (
            capture_vision_source(vision, local_session_id, session),
            session,
            binding_game_identity(session),
            generation,
            room,
        )

    def box_source_is_current(source):
        vision_source, session, identity, generation, room = source
        return (
            generation == app.state.box_sso.active_generation
            and app.state.pvp_box_bridge.rooms.for_local(generation, session.session_id) is room
            and binding_game_identity(session) == identity
            and vision_source_is_current(getattr(app.state, "vision", None), vision_source)
        )

    def apply_pvp_box_state(local_session_id: str, state: dict, *, source, catch_up_current_binding=False) -> dict:
        return _apply_pvp_box_state(
            app,
            local_session_id,
            state,
            source=source,
            catch_up_current_binding=catch_up_current_binding,
        )

    async def forward_box_pvp_action(session, current_user, method, path, body=None):
        from katrain.web.core.pvp_box_bridge import PvpBoxAuthError, PvpBoxRemoteError

        guard_session_reader(session, current_user, path)
        bridge = getattr(app.state, "pvp_box_bridge", None)
        if bridge is None:
            raise HTTPException(status_code=503, detail="Central lobby unavailable")
        vision_source = capture_box_source(session.session_id, session)
        try:
            payload = await bridge.forward_action(
                app.state.box_sso.active_generation, session.session_id, method, path, body
            )
        except PvpBoxAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except PvpBoxRemoteError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            raise HTTPException(status_code=exc.response.status_code, detail=exc.response.text) from exc
        if isinstance(payload.get("state"), dict):
            payload["state"] = apply_pvp_box_state(session.session_id, payload["state"], source=vision_source)
            manager.broadcast_to_session(session.session_id, {"type": "game_update", "state": payload["state"]})
        return payload

    async def proxy_pvp_websocket(
        websocket, bridge, generation, local_user_id, path, transform, on_disconnect=None, capture_source=None
    ):
        """Relay a box-origin socket to the central authority without exposing its token."""
        from katrain.web.core.pvp_box_bridge import PvpBoxAuthError, PvpBoxRemoteError
        from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

        await websocket.accept()
        app.state.box_sso.register_socket(websocket)
        try:
            connector = await bridge.upstream_websocket(generation, local_user_id, path)
            async with connector as upstream:

                async def to_central():
                    while True:
                        payload = await websocket.receive_json()
                        bridge.check_user(generation, local_user_id)
                        await upstream.send(json.dumps(payload))

                async def to_box():
                    while True:
                        payload = await _receive_box_pvp_message(
                            upstream,
                            capture_source=capture_source,
                            check_user=lambda: bridge.check_user(generation, local_user_id),
                            transform=transform,
                        )
                        await websocket.send_json(payload)

                tasks = {asyncio.create_task(to_central()), asyncio.create_task(to_box())}
                try:
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except WebSocketDisconnect:
            pass
        except asyncio.CancelledError:
            pass
        except ConnectionClosedOK as exc:
            close = exc.rcvd
            try:
                await websocket.close(code=close.code if close is not None else 1000, reason="session_closed")
            except Exception:
                pass
        except PvpBoxAuthError:
            await websocket.send_json({"type": "error", "code": "BOX_SESSION_REVOKED"})
            await websocket.close(code=1008, reason="authentication_required")
        except Exception as exc:
            if isinstance(exc, ConnectionClosedError) and exc.rcvd is not None and exc.rcvd.code == 1008:
                # Keep authentication rejection terminal. Do not forward or log
                # the central close reason, which may contain credential details.
                try:
                    await websocket.send_json({"type": "error", "code": "BOX_SESSION_REVOKED"})
                    await websocket.close(code=1008, reason="authentication_required")
                except Exception:
                    pass
                return
            logging.getLogger("katrain_web.pvp_box").warning("Central PvP WebSocket disconnected", exc_info=True)
            if on_disconnect is not None:
                on_disconnect()
            try:
                await websocket.send_json(
                    {"type": "error", "code": "CENTRAL_DISCONNECTED", "message": "Central lobby disconnected"}
                )
                await websocket.close(code=1013)
            except Exception:
                pass
        finally:
            app.state.box_sso.discard_socket(websocket)

    # NOTE: /ws/lobby MUST be defined BEFORE /ws/{session_id} to avoid routing conflicts
    @app.websocket("/ws/lobby")
    async def lobby_websocket_endpoint(websocket: WebSocket):
        from katrain.web.api.v1.endpoints.auth import get_user_from_token
        from katrain.web.core.box_sso import is_guest_user, resolve_websocket_token, strict_box_sso_enabled

        logger = logging.getLogger("katrain_web")
        token = resolve_websocket_token(websocket)
        if not token:
            logger.warning("Lobby WebSocket: No token provided, closing connection")
            await websocket.accept()
            await websocket.close(code=1008, reason="No token provided")
            return

        try:
            current_user = await get_user_from_token(token=token, repo=app.state.user_repo, box_sso=app.state.box_sso)
        except Exception as e:
            logger.warning(f"Lobby WebSocket: Token validation failed: {e}")
            await websocket.accept()
            await websocket.close(code=1008, reason="Invalid token")
            return

        if is_guest_user(current_user):
            logger.info("Lobby WebSocket: rejecting guest (read-only, no multiplayer)")
            await websocket.accept()
            await websocket.close(code=1008, reason="Guest not allowed in lobby")
            return

        bridge = getattr(app.state, "pvp_box_bridge", None)
        if strict_box_sso_enabled() and bridge is not None:
            from katrain.web.core.pvp_box_bridge import PvpBoxAuthError

            generation = app.state.box_sso.active_generation
            try:
                central_user_id = (await bridge.identity(generation, current_user.id))["user_id"]
            except PvpBoxAuthError:
                await websocket.accept()
                await websocket.send_json({"type": "error", "code": "BOX_SESSION_REVOKED"})
                await websocket.close(code=1008, reason="authentication_required")
                return
            except Exception:
                await websocket.accept()
                await websocket.send_json(
                    {"type": "error", "code": "CENTRAL_DISCONNECTED", "message": "Central lobby disconnected"}
                )
                await websocket.close(code=1013)
                return

            def transform_lobby(message):
                if message.get("type") == "match_found":
                    return bridge.rewrite_match(generation, current_user.id, central_user_id, message)
                return message

            await proxy_pvp_websocket(websocket, bridge, generation, current_user.id, "/ws/lobby", transform_lobby)
            bridge.rooms.lobby_disconnected(generation)
            return

        await websocket.accept()
        if strict_box_sso_enabled():
            app.state.box_sso.register_socket(websocket)
        lobby_manager = app.state.lobby_manager
        lobby_manager.add_user(current_user.id, websocket)
        logger.info(
            f"User {current_user.username} (ID: {current_user.id}) joined the lobby. Online users: {lobby_manager.get_online_user_ids()}"
        )
        try:
            # Broadcast update immediately
            await lobby_manager.broadcast(
                {"type": "lobby_update", "online_count": len(lobby_manager.get_online_user_ids())}
            )
            while True:
                message = await websocket.receive_json()
                msg_type = message.get("type")
                if msg_type == "ping":
                    await websocket.send_json({"type": "pong"})

                elif msg_type == "start_matchmaking":
                    from katrain.web.core.pvp_lobby_bots import human_ladder_rungs, playable_rungs

                    game_type = message.get("game_type", "free")
                    logging.getLogger("katrain_web").info(
                        f"User {current_user.username} (ID: {current_user.id}) started matchmaking for {game_type}"
                    )

                    if game_type not in ("free", "rated"):
                        await websocket.send_json({"type": "error", "code": "INVALID_GAME_TYPE"})
                        continue
                    rung = human_ladder_rungs(app.state.session_factory, [current_user.id]).get(current_user.id)
                    if rung not in {level.rung for level in playable_rungs()}:
                        await websocket.send_json(
                            {
                                "type": "error",
                                "code": "PLACEMENT_REQUIRED",
                                "message": "Finish placement in 升降级对弈 before matchmaking.",
                            }
                        )
                        continue
                    try:
                        match = app.state.matchmaker.add_to_queue(current_user.id, "free", websocket, rung=rung)
                    except ValueError:
                        await websocket.send_json({"type": "error", "code": "ALREADY_PLAYING"})
                        continue
                    if match:
                        runtime = getattr(app.state, "pvp_lobby_bots", None)
                        if runtime is not None:
                            runtime.cancel_human_wait(match.player1_id)
                            runtime.cancel_human_wait(match.player2_id)
                        current_rungs = human_ladder_rungs(
                            app.state.session_factory, [match.player1_id, match.player2_id]
                        )
                        if any(current_rungs.get(user_id) != rung for user_id in (match.player1_id, match.player2_id)):
                            app.state.matchmaker.release_users(match.player1_id, match.player2_id, owner=match.match_id)
                            for ws in (match.player1_socket, match.player2_socket):
                                try:
                                    await ws.send_json({"type": "error", "code": "PLACEMENT_REQUIRED"})
                                except Exception:
                                    pass
                            continue
                        logging.getLogger("katrain_web").info(f"Match found: {match.player1_id} vs {match.player2_id}")
                        # Fetch Usernames
                        user_repo = app.state.user_repo
                        u1 = user_repo.get_user_by_id(match.player1_id)
                        u2 = user_repo.get_user_by_id(match.player2_id)

                        # Create Multiplayer Session
                        # Randomly assign B/W
                        import random

                        if random.random() < 0.5:
                            pb, pw = match.player1_id, match.player2_id
                            pb_name, pw_name = u1.get("username") if u1 else "Black", (
                                u2.get("username") if u2 else "White"
                            )
                        else:
                            pb, pw = match.player2_id, match.player1_id
                            pb_name, pw_name = u2.get("username") if u2 else "Black", (
                                u1.get("username") if u1 else "White"
                            )

                        game_session = None
                        try:
                            game_session = app.state.session_manager.create_multiplayer_session(
                                pb,
                                pw,
                                b_name=pb_name,
                                w_name=pw_name,
                                initial_game_type="free",
                                skip_initial_analysis=True,
                            )
                            if not app.state.matchmaker.bind_session(match.match_id, game_session.session_id, pb, pw):
                                raise RuntimeError("match reservation changed during room creation")
                        except Exception:
                            if game_session is not None:
                                manager.remove_session(game_session.session_id)
                            app.state.matchmaker.release_users(pb, pw, owner=match.match_id)
                            for ws in (match.player1_socket, match.player2_socket):
                                try:
                                    await ws.send_json({"type": "error", "code": "SESSION_UNAVAILABLE"})
                                except Exception:
                                    pass
                            continue

                        # Found a match!
                        match_payload = {
                            "type": "match_found",
                            "match_id": match.match_id,
                            "session_id": game_session.session_id,
                            "game_type": match.game_type,
                            "players": {
                                "player_b": pb,
                                "player_w": pw,
                                "player_b_name": pb_name,
                                "player_w_name": pw_name,
                            },
                        }

                        # Send reliably
                        sent1 = sent2 = False
                        try:
                            await match.player1_socket.send_json(
                                {**match_payload, "my_color": "B" if match.player1_id == pb else "W"}
                            )
                            sent1 = True
                        except Exception as e:
                            logger.error(f"Failed to send match to Player 1: {e}")

                        try:
                            await match.player2_socket.send_json(
                                {**match_payload, "my_color": "B" if match.player2_id == pb else "W"}
                            )
                            sent2 = True
                        except Exception as e:
                            logger.error(f"Failed to send match to Player 2: {e}")
                        if not (sent1 and sent2):
                            app.state.session_manager.remove_session(game_session.session_id)
                            for ws, sent in ((match.player1_socket, sent1), (match.player2_socket, sent2)):
                                if sent:
                                    try:
                                        await ws.send_json({"type": "error", "code": "MATCH_CANCELLED"})
                                    except Exception:
                                        pass
                            continue
                        await lobby_manager.broadcast({"type": "lobby_update"})
                    else:
                        runtime = getattr(app.state, "pvp_lobby_bots", None)
                        if runtime is not None:
                            runtime.schedule_human_wait(current_user.id, current_user.username, rung, websocket)

                elif msg_type == "stop_matchmaking":
                    app.state.matchmaker.remove_from_queue(current_user.id, websocket)
                    runtime = getattr(app.state, "pvp_lobby_bots", None)
                    if runtime is not None:
                        runtime.cancel_human_wait(current_user.id, websocket)

                elif msg_type == "invite":
                    target_id = message.get("target_id")
                    if target_id and target_id != current_user.id:
                        runtime = getattr(app.state, "pvp_lobby_bots", None)
                        if type(target_id) is int and target_id < 0 and runtime is not None:
                            # Direct invitations are nonranking games at the chosen opponent's strength.
                            # Placement and same-rung restrictions belong only to quick matchmaking.
                            try:
                                game_session = runtime.create_human_bot_game(
                                    current_user.id, current_user.username, target_id
                                )
                            except Exception:
                                logging.getLogger("katrain_web").exception("bot invitation failed")
                                await websocket.send_json({"type": "error", "code": "SESSION_UNAVAILABLE"})
                                continue
                            if game_session is None:
                                await websocket.send_json({"type": "error", "code": "BOT_UNAVAILABLE"})
                                continue
                            pb, pw = game_session.player_b_id, game_session.player_w_id
                            try:
                                await websocket.send_json(
                                    {
                                        "type": "match_found",
                                        "session_id": game_session.session_id,
                                        "game_type": "free",
                                        "players": {"player_b": pb, "player_w": pw},
                                        "my_color": "B" if pb == current_user.id else "W",
                                    }
                                )
                            except Exception:
                                manager.remove_session(game_session.session_id)
                                continue
                            await lobby_manager.broadcast({"type": "lobby_update"})
                            continue
                        # Find target sockets
                        # Note: accessing _online_users directly as get_online_user_ids only returns keys
                        # We need to expose sockets or lock properly. LobbyManager._online_users is internal but we are in the same module logic context mostly.
                        # Ideally LobbyManager should expose a method 'send_to_user'
                        with lobby_manager._lock:
                            target_sockets = list(lobby_manager._online_users.get(target_id, []))

                        if target_sockets:
                            invite_payload = {
                                "type": "invitation",
                                "from_id": current_user.id,
                                "from_name": current_user.username,
                                "mode": message.get("mode", "free"),
                            }
                            for ws in target_sockets:
                                try:
                                    await ws.send_json(invite_payload)
                                except:
                                    pass

                            # 记一笔 —— `accept_invite` 认的就是这份记录。
                            lobby_manager.record_invite(current_user.id, target_id)

                            # Confirm to sender
                            await websocket.send_json({"type": "info", "message": "Invitation sent."})
                        else:
                            await websocket.send_json({"type": "error", "message": "User is offline or not in lobby."})

                elif msg_type == "accept_invite":
                    target_id = message.get("target_id")  # The inviter
                    # ⚠️ **判别位是「他邀请过我没有」,不是「target_id 是不是个在线用户」。**
                    # 这里原来只判 `if target_id:` 就直接建局并把 match_found 推给对方 ——
                    # 对方前端收到就导航进对局室 ⇒ 任何登录用户都能把任意在线用户
                    # 拽进一局棋,被拽的人一次点击都没有过。
                    # 「不是自己 + 对方在线」这类校验挡不住它(攻击者传的本来就是在线用户),
                    # 只有这份 pending 记录能。`consume_invite` 是**一次性**的:
                    # 同一封邀请开不出第二局。
                    if (
                        target_id
                        and target_id != current_user.id
                        and lobby_manager.consume_invite(target_id, current_user.id)
                    ):
                        with lobby_manager._lock:
                            target_sockets = list(lobby_manager._online_users.get(target_id, []))
                        if not target_sockets:
                            await websocket.send_json({"type": "error", "code": "INVITE_NOT_PENDING"})
                            continue
                        # Fetch Usernames
                        user_repo = app.state.user_repo
                        all_users = user_repo.list_users()
                        users_by_id = {u["id"]: u["username"] for u in all_users}

                        # Create Session (Inviter = Black, Acceptor = White by default, or random)
                        pb, pw = target_id, current_user.id

                        reservation = app.state.matchmaker.reserve_invitation(pb, pw)
                        if reservation is None:
                            await websocket.send_json({"type": "error", "code": "ALREADY_PLAYING"})
                            continue
                        game_session = None
                        try:
                            game_session = app.state.session_manager.create_multiplayer_session(
                                pb,
                                pw,
                                b_name=users_by_id.get(pb),
                                w_name=users_by_id.get(pw),
                                initial_game_type="free",
                                skip_initial_analysis=True,
                            )
                            if not app.state.matchmaker.bind_session(reservation, game_session.session_id, pb, pw):
                                raise RuntimeError("invitation reservation changed during room creation")
                        except Exception:
                            if game_session is not None:
                                manager.remove_session(game_session.session_id)
                            app.state.matchmaker.release_users(pb, pw, owner=reservation)
                            await websocket.send_json({"type": "error", "code": "SESSION_UNAVAILABLE"})
                            continue

                        match_payload = {
                            "type": "match_found",
                            "session_id": game_session.session_id,
                            "game_type": "free",  # Direct invites are free for now
                            "players": {"player_b": pb, "player_w": pw},
                        }

                        # Send to Inviter
                        delivered = []
                        for ws in target_sockets:
                            try:
                                await ws.send_json({**match_payload, "my_color": "B"})
                                delivered.append(ws)
                            except:
                                pass
                        if not delivered:
                            manager.remove_session(game_session.session_id)
                            await websocket.send_json({"type": "error", "code": "INVITE_NOT_PENDING"})
                            continue
                        try:
                            await websocket.send_json({**match_payload, "my_color": "W"})
                        except Exception:
                            manager.remove_session(game_session.session_id)
                            for ws in delivered:
                                try:
                                    await ws.send_json({"type": "error", "code": "MATCH_CANCELLED"})
                                except Exception:
                                    pass
                            continue
                    else:
                        # 🔴 **这个 else 原来没有。** 2026-08-25 给 `accept_invite` 加了
                        # `consume_invite`(一次性 + `INVITE_TTL_SECONDS = 120`)之后,
                        # 邀请过期或已被消费时这里**什么都不发**,而前端点完就关窗
                        # ⇒ 用户按下「接受并开局」,屏上一点反应都没有。
                        #
                        # **是那次提交自己造出来的静默失败**:在它之前 accept 恒成功
                        # (不安全,但不会没反应)。判据同「坏了和好着在用户那里看起来一样吗」——
                        # 这里的答案曾经是「一样」。
                        #
                        # 只发 `code`,话由前端说:这条链上另一处(`PLACEMENT_REQUIRED`)
                        # 就是这么办的,而后端的英文 detail 是写给运维的。
                        await websocket.send_json(
                            {
                                "type": "error",
                                "code": "INVITE_NOT_PENDING",
                                "message": "invite expired or already used",
                            }
                        )

        except WebSocketDisconnect:
            logging.getLogger("katrain_web").info(f"User {current_user.username} disconnected from lobby.")
            pass
        finally:
            app.state.box_sso.discard_socket(websocket)
            app.state.matchmaker.remove_from_queue(current_user.id, websocket)
            runtime = getattr(app.state, "pvp_lobby_bots", None)
            if runtime is not None:
                runtime.cancel_human_wait(current_user.id, websocket)
            lobby_manager.discard_invites_for(current_user.id)
            lobby_manager.remove_user(current_user.id, websocket)
            await lobby_manager.broadcast(
                {"type": "lobby_update", "online_count": len(lobby_manager.get_online_user_ids())}
            )

    # NOTE (ordering is load-bearing): /ws/vision MUST be registered BEFORE the
    # /ws/{session_id} param route. Starlette matches websocket routes in registration
    # order; if the param route comes first it captures /ws/vision as session_id="vision"
    # and closes it with 1008 "Session not found", silently killing ALL vision events to
    # the kiosk (physical tsumego then hangs forever at "clear board"). Do not reorder.
    @app.websocket("/ws/vision")
    async def vision_websocket(websocket: WebSocket):
        """Vision event WebSocket — concurrent reader/writer with event-driven queue wake."""
        await websocket.accept()
        vision = getattr(app.state, "vision", None)
        if vision is None:
            await websocket.close(code=1008, reason="Vision service not enabled")
            return
        log = logging.getLogger("katrain_web.vision")
        queue: asyncio.Queue = asyncio.Queue()
        app.state.vision_ws_clients[websocket] = queue
        log.info("[DIAG-WS] /ws/vision CONNECTED (clients now %d)", len(app.state.vision_ws_clients))
        sender_task: asyncio.Task | None = None
        receiver_task: asyncio.Task | None = None
        try:
            refresh_fn = getattr(vision, "refresh_status", None)
            if callable(refresh_fn):
                refresh_fn()
            last_status = _build_vision_status_payload(app, vision)
            await websocket.send_json(last_status)

            async def _send_queue_item(item):
                if isinstance(item, dict) and item.get("_ws_pong"):
                    await websocket.send_json({"type": "pong"})
                else:
                    await _send_vision_generation_item(app, websocket, item)

            async def _sender():
                nonlocal last_status
                while True:
                    got_item, item = await _await_or_timeout(queue.get(), timeout=2.0)
                    if got_item:
                        await _send_queue_item(item)
                        while not queue.empty():
                            await _send_queue_item(queue.get_nowait())
                    if callable(refresh_fn):
                        refresh_fn()
                    status_payload = _build_vision_status_payload(app, vision)
                    if status_payload != last_status:
                        await websocket.send_json(status_payload)
                        last_status = status_payload

            async def _receiver():
                while True:
                    try:
                        message = await websocket.receive_json()
                    except WebSocketDisconnect:
                        log.info("[DIAG-WS] /ws/vision client WebSocketDisconnect")
                        return
                    if isinstance(message, dict) and message.get("type") == "ping":
                        queue.put_nowait({"_ws_pong": True})

            sender_task = asyncio.create_task(_sender())
            receiver_task = asyncio.create_task(_receiver())
            done, pending = await asyncio.wait(
                [sender_task, receiver_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.wait(pending)
            for task in (sender_task, receiver_task):
                if not task.done() or task.cancelled():
                    continue
                exc = task.exception()
                if exc is None:
                    continue
                if isinstance(exc, WebSocketDisconnect):
                    log.info("[DIAG-WS] /ws/vision client WebSocketDisconnect")
                else:
                    log.warning("[DIAG-WS] /ws/vision handler error: %r", exc, exc_info=exc)
        except WebSocketDisconnect:
            log.info("[DIAG-WS] /ws/vision client WebSocketDisconnect")
        except Exception as exc:  # DIAG: surface any non-disconnect error that silently drops the socket
            log.warning("[DIAG-WS] /ws/vision handler error: %r", exc, exc_info=exc)
        finally:
            app.state.vision_ws_clients.pop(websocket, None)
            log.info("[DIAG-WS] /ws/vision DISCONNECTED (clients now %d)", len(app.state.vision_ws_clients))
            remaining = [t for t in (sender_task, receiver_task) if t is not None and not t.done()]
            for task in remaining:
                task.cancel()
            if remaining:
                await asyncio.wait(remaining)
            for task in (sender_task, receiver_task):
                if task is not None and task.done() and not task.cancelled():
                    task.exception()

    @app.websocket("/ws/{session_id}")
    async def websocket_endpoint(websocket: WebSocket, session_id: str):
        from katrain.web.api.v1.endpoints.auth import get_user_from_token
        from katrain.web.core.box_sso import resolve_websocket_token, strict_box_sso_enabled
        from katrain.web.core.pvp_box_bridge import PvpBoxAuthError

        strict_box = strict_box_sso_enabled()
        token = resolve_websocket_token(websocket)
        # 「没带凭据」与「凭据是坏的」是两回事,分开处理:
        #   坏凭据 -> 1008,和从前一样(有人拿着过期/伪造的 token 来,那就是错误);
        #   没凭据 -> current_user=None,交给下面的 `guard_session_reader` 定夺 ——
        #            无人认领的匿名局放行,有主人的局照旧 1008。
        # 这条通道是承重的:AI 的每一手只经 WS 广播推过来(interface.py 的
        # `_do_ai_move_and_broadcast` 后台线程),连不上 = 游客点完第一手棋盘就再也不动。
        current_user = None
        if token:
            try:
                current_user = await get_user_from_token(
                    token=token, repo=app.state.user_repo, box_sso=app.state.box_sso
                )
            except Exception:
                await websocket.accept()
                await websocket.close(code=1008, reason="Invalid token")
                return
        bridge = getattr(app.state, "pvp_box_bridge", None)
        generation = app.state.box_sso.active_generation if strict_box else None
        room = bridge.rooms.for_local(generation, session_id) if strict_box and bridge is not None else None
        if strict_box and bridge is not None and room is None:
            try:
                unmapped_session = manager.get_session(session_id)
            except KeyError:
                unmapped_session = None
            if unmapped_session is not None and getattr(unmapped_session, "game_type", None) == "pvp_lobby":
                await websocket.accept()
                await websocket.close(code=1008, reason="Room unavailable")
                return
        if room is not None:
            if current_user is None or current_user.id != room.local_user_id:
                await websocket.accept()
                await websocket.close(code=1008, reason="Room unavailable")
                return
            try:
                session = manager.get_session(session_id)
                bridge.check_user(generation, current_user.id)
            except (KeyError, PvpBoxAuthError):
                await websocket.accept()
                await websocket.close(code=1008, reason="Room unavailable")
                return

            if session.game_ended and isinstance(session.last_state, dict):
                await websocket.accept()
                app.state.box_sso.register_socket(websocket)
                session.sockets.add(websocket)
                try:
                    bridge.check_user(generation, current_user.id)
                    await websocket.send_json({"type": "game_update", "state": session.last_state})
                    await websocket.close(code=1000, reason="session_closed")
                except PvpBoxAuthError:
                    try:
                        await websocket.close(code=1008, reason="Room unavailable")
                    except RuntimeError:
                        pass
                except (WebSocketDisconnect, RuntimeError):
                    pass
                finally:
                    session.sockets.discard(websocket)
                    app.state.box_sso.discard_socket(websocket)
                return

            room_source = capture_box_source(session_id, session)
            vision_source = room_source

            def capture_room_receive():
                nonlocal vision_source
                # The connection keeps its original session/game/room/auth identity.
                # Only a NEW receive can capture a new binding; an in-flight await cannot.
                vision_source = (
                    capture_vision_source(getattr(app.state, "vision", None), session_id, session),
                    *room_source[1:],
                )
                return vision_source

            def transform_room(payload, source):
                if (
                    source[1] is not session
                    or source[2] != binding_game_identity(session)
                    or source[3] != app.state.box_sso.active_generation
                    or bridge.rooms.for_local(source[3], session_id) is not source[4]
                ):
                    return payload
                if payload.get("type") == "game_update" and isinstance(payload.get("state"), dict):
                    state = bridge.rewrite_state(generation, session_id, payload["state"])
                    state = apply_pvp_box_state(session_id, state, source=source, catch_up_current_binding=True)
                    return {**payload, "state": state}
                if payload.get("type") == "game_end" and isinstance(payload.get("data"), dict):
                    result = payload["data"].get("result")
                    if isinstance(result, str) and result:
                        state = session_state_for_read(session)
                        state = {**state, "end_result": result, "awaiting_count": False, "degraded": False}
                        apply_pvp_box_state(session_id, state, source=source, catch_up_current_binding=True)
                return payload

            session.sockets.add(websocket)
            try:

                def on_disconnect():
                    physical_play = getattr(app.state, "physical_play", None)
                    vision = getattr(app.state, "vision", None)
                    if physical_play is not None and box_source_is_current(vision_source):
                        physical_play.enter_remote_disconnected()

                await proxy_pvp_websocket(
                    websocket,
                    bridge,
                    generation,
                    current_user.id,
                    f"/ws/{room.central_session_id}",
                    transform_room,
                    on_disconnect,
                    capture_source=capture_room_receive,
                )
            finally:
                session.sockets.discard(websocket)
            return
        try:
            session = manager.get_session(session_id)
        except KeyError:
            await websocket.accept()
            await websocket.close(code=1008, reason="Session not found")
            return
        try:
            guard_session_viewer(session, current_user, "session websocket")
            if not is_ai_ladder_ranked_session(session):
                guard_user_has_no_pending_ranked_game(app, current_user, "session websocket")
        except HTTPException:
            await websocket.accept()
            await websocket.close(code=1008, reason="Session unavailable")
            return

        await websocket.accept()
        if strict_box:
            app.state.box_sso.register_socket(websocket)
        session.sockets.add(websocket)
        if not strict_box:
            session.spectator_presence.join_socket(websocket, current_user.id if current_user is not None else None)
        # 棋盘已经在屏上了 ⇒ 钟可以起步(Fan 2026-09-20:「我要看到电子棋盘再开始计时」)。
        #
        # ⚠️ 只对**没有视觉的部署**成立。盒子上 `physicalPlay = !screenFallback && isVisionEnabled`
        # (GamePage.tsx:280)—— `isVisionEnabled` 是设备能力不是单局设置,所以板上每一局都是实体盘局,
        # 而 WS 永远比视觉绑定先到。在那里用 WS 起步,正是把 RK3562 实测那 69 秒又记回人类头上
        # (10:36:10 建局 / 10:37:19 才绑上,中间用户在标定屏、碰不到棋盘)。
        # 板上由 `api/v1/endpoints/vision.py` 的 bind_session 起步;屏幕降级的局由「第一手落下」
        # 在 `interface.update_timer` 里兜底。
        try:
            vision_service = getattr(app.state, "vision", None)
            if (
                not session_owner_ids(session)
                or (current_user is not None and current_user.id in session_owner_ids(session))
            ) and (vision_service is None or not vision_service.enabled):
                if session.katrain.start_clock():
                    logging.getLogger("katrain_web").info(
                        "Clock started for session %s (game websocket connected)", session_id
                    )
            state = session_state_for_read(session)
            state["sockets_count"] = len(session.sockets)
            # Send initial state to this client
            await websocket.send_json({"type": "game_update", "state": state})
            # Legacy `count` stays the raw socket count; the additive field counts people.
            if not strict_box:
                manager.broadcast_spectator_count(session, force=True)
            else:
                manager.broadcast_to_session(session_id, {"type": "spectator_count", "count": len(session.sockets)})
            while True:
                message = await websocket.receive_json()
                if message.get("type") == "ping":
                    await websocket.send_json({"type": "pong"})
                elif message.get("type") == "chat":
                    # 未登录的连接没有可填的身份。身份两项是**服务端**填的(见下),所以这里
                    # 只能拒绝,不能退回「让客户端自己写 sender」那条老路。
                    # 说一句而不是静默丢弃:静默丢弃时发言的人看不出自己没发出去。
                    if current_user is None:
                        await websocket.send_json({"type": "error", "code": "chat_requires_identity"})
                        continue
                    # 身份两项由**服务端**填,正文是唯一采信的客户端输入。
                    # 在这之前这里是 `broadcast_to_session(session_id, message)` —— 把客户端
                    # 原样送来的 dict 整包广播回房间,于是 `sender` 是发送方自己写的
                    # (任何能连上这个房间的登录用户都能冒名发言),而且 payload 无长度上限。
                    # 三棋共享侧 `lobby_api/ws.py::_handle_chat` 修的是同一个病,wire 契约
                    # `shapes.Chat` 把结论钉成了字段名:**叫 `from_name` 不叫 `sender`**。
                    text = message.get("text")
                    if not isinstance(text, str):
                        await websocket.send_json({"type": "error", "code": "chat_text_required"})
                        continue
                    text = text.strip()
                    if not text:
                        await websocket.send_json({"type": "error", "code": "chat_text_empty"})
                        continue
                    # 超长**拒绝**而不是截断:静默截断会让发出去的和收到的不是同一句话,
                    # 而发送方看不出被改过。上限口径与共享侧 `CHAT_MAX_LEN` 一致。
                    if len(text) > CHAT_MAX_LEN:
                        await websocket.send_json({"type": "error", "code": "chat_text_too_long"})
                        continue
                    manager.broadcast_to_session(
                        session_id,
                        {
                            "type": "chat",
                            "from_id": current_user.id,
                            "from_name": current_user.username,
                            "text": text,
                        },
                    )
        except WebSocketDisconnect:
            pass  # 客户端走了,正常。finally: 照常跑。
        except RuntimeError as exc:
            # A server-initiated close (_close_sockets, session.py) can land between
            # receive_json() calls: starlette flips application_state to DISCONNECTED,
            # and the next receive_json() raises RuntimeError rather than
            # WebSocketDisconnect. finally: below still runs either way.
            #
            # 但 RuntimeError 不止这一个来源 —— `session.katrain.get_state()`、首帧
            # `send_json`、聊天循环抛出的都会落到这里。这个 except 变宽之前它们会冒到
            # uvicorn 被记成未处理的 ASGI 异常;要是这里一声不吭,整条分支上就多出唯一一处
            # 「以前会报、现在静默」的地方。⇒ 预期内的那一种(我们自己把它关了,
            # application_state 已是 DISCONNECTED)降到 debug,其余照常 warning 并带栈。
            if websocket.application_state == WebSocketState.DISCONNECTED:
                logging.getLogger("katrain_web").debug(
                    "session websocket %s ended after a server-initiated close: %s", session_id, exc
                )
            else:
                logging.getLogger("katrain_web").warning("session websocket %s failed", session_id, exc_info=True)
        finally:
            if strict_box:
                app.state.box_sso.discard_socket(websocket)
            session.sockets.discard(websocket)
            session.spectator_presence.leave_socket(websocket)
            if not strict_box:
                manager.broadcast_spectator_count(session, force=True)
            elif session.sockets:
                manager.broadcast_to_session(session_id, {"type": "spectator_count", "count": len(session.sockets)})

    # Only known Galaxy pages receive the SPA shell; other paths remain real 404s.
    async def serve_galaxy_app():
        return FileResponse(static_root / "index.html", headers={"Cache-Control": "no-cache"})

    galaxy_paths = (
        "/",
        "/play",
        "/play/ai",
        "/play/game/{session_id}",
        "/play/human",
        "/play/human/room/{session_id}",
        "/research",
        "/membership",
        "/report",
        "/report/{task_id}",
        "/kifu",
        "/kifu/{album_id}/replay",
        "/kifu/{album_id}/report",
        "/live",
        "/live/{match_id}",
        "/tsumego",
        "/tsumego/problem/{problem_id}",
        "/tsumego/{level}",
        "/tsumego/{level}/{category}",
        "/tsumego/{level}/{category}/{unit}",
        "/tutorials",
        "/tutorials/book/{book_id}",
        "/tutorials/section/{section_id}",
        "/tutorials/{category}",
    )
    for path in galaxy_paths:
        # The final static mount wins over automatic slash redirects, so register both.
        for route_path in (path,) if path == "/" else (path, path + "/"):
            app.add_api_route(
                route_path,
                serve_galaxy_app,
                methods=["GET", "HEAD"],
                response_class=FileResponse,
                include_in_schema=False,
            )

    # SPA Routing for Kiosk UI
    @app.get("/kiosk", response_class=FileResponse)
    @app.get("/kiosk/{full_path:path}", response_class=FileResponse)
    async def serve_kiosk_app(full_path: str = None):
        return FileResponse(static_root / "index.html", headers={"Cache-Control": "no-cache"})

    # SPA Routing for Video Recorder
    @app.get("/record", response_class=FileResponse)
    async def serve_record_app():
        return str(static_root / "index.html")

    # Catch-all for other static files (like vite.svg and JS/CSS in assets/)
    app.mount("/", StaticFiles(directory=static_root, html=True), name="root")

    return app


async def _cleanup_loop(manager: SessionManager):
    """定时回收过期会话。

    `cleanup_expired()` 是**同步**方法，而且它做的事里包含关停 KataGo 子进程 ——
    直接 `manager.cleanup_expired()` 就是把这段活儿跑在事件循环线程上，
    它一慢，整个服务对所有请求就没有响应。`to_thread` 把它挪到线程池里，
    事件循环在这期间照常收发。

    （`session.py` 那边已经把「持锁关引擎」拆掉了，`engine.py` 那边给 join 加了上界。
      三处是同一个故障的三段：**别在事件循环上做**、**别持着锁做**、**别无限等**。
      少改任何一处，另外两处都还能把服务挂住。）

    一轮失败不停表：吞掉异常继续下一轮。清理停摆的后果是会话越积越多，
    比循环悄悄死掉、谁都不知道要好 —— 所以这里记 warning，不是静默 pass。
    """
    while True:
        await asyncio.sleep(30)
        try:
            await asyncio.to_thread(manager.cleanup_expired)
        except Exception:
            logging.getLogger("katrain_web").warning("session cleanup sweep failed", exc_info=True)


REPORT_SETTLEMENT_INTERVAL_SECONDS = 60


def _reconcile_membership_reservations(session_factory):
    """Cloud authority only; both services flush and this boundary commits once."""
    from datetime import datetime, timezone
    from katrain.web.core import billing_operations, payments

    db = session_factory()
    try:
        instant = datetime.now(timezone.utc)
        billing_operations.reconcile_expired_positions(db, now=instant)
        payments.reconcile_pending_orders(db, now=instant, settings=settings, limit=100)
        db.commit()
    except Exception:
        db.rollback()
        logging.getLogger("katrain_web").warning("Membership reservation sweep failed", exc_info=True)
    finally:
        db.close()


async def _wechat_payment_reconciliation_loop(session_factory):
    """Server-only recovery, independent of report/reservation maintenance."""
    from datetime import datetime, timezone
    from katrain.web.core.wechat_payments import reconcile_due_orders

    while True:
        await asyncio.sleep(5)
        try:
            await asyncio.to_thread(
                reconcile_due_orders, session_factory, now=datetime.now(timezone.utc), settings=settings, limit=20
            )
        except Exception:
            logging.getLogger("katrain_web").warning("WeChat payment sweep failed", exc_info=True)


async def _report_settlement_loop(session_factory):
    """定时对账：把终态但仍持预扣的复盘任务结清。

    这是兜底，不是主路径 —— `/billing/quota` 在返回余额前会先结算本用户
    （见 Task 11），用户看到的数不依赖这个循环的节奏。这个循环存在是为了
    "没人正好去查额度" 的复盘任务也能在合理时间内把预扣落定，而不是无限期
    停在 reserved（结算不是回收器：不结算不会退钱，只会一直不完整）。

    一轮失败不停表，吞掉异常继续下一轮 —— 跟 `_cleanup_loop` 同一个理由：
    循环悄悄死掉比一次失败更糟，所以记 warning 而不是让异常往外传。
    """
    while True:
        await asyncio.sleep(REPORT_SETTLEMENT_INTERVAL_SECONDS)
        await asyncio.to_thread(_reconcile_membership_reservations, session_factory)
        try:
            from katrain.web.core import report_settlement

            db = session_factory()
            try:
                await asyncio.to_thread(report_settlement.settle_finished_reports, db)
            finally:
                db.close()
        except Exception:
            logging.getLogger("katrain_web").warning("report settlement sweep failed", exc_info=True)

        try:
            from katrain.web.core import report_reaper

            db = session_factory()
            try:
                await asyncio.to_thread(report_reaper.reap_orphaned_report_charges, db)
                await asyncio.to_thread(report_reaper.reap_stale_authorizing, db)
            finally:
                db.close()
        except Exception:
            logging.getLogger("katrain_web").warning("report reaper sweep failed", exc_info=True)


# Boxes report in every 30s against a 5-minute takeover window, so ten consecutive failures
# still leave the game untakeable. That ratio is the point: one flaky sweep must never be
# enough to make a live game look abandoned.
AI_LADDER_HEARTBEAT_INTERVAL_SECONDS = 30


async def _send_ai_ladder_heartbeats(app: FastAPI) -> None:
    """One sweep: tell the authority that every ranked game running here is still being played."""

    targets = app.state.session_manager.ai_ladder_liveness_targets()
    if not targets:
        return
    remote_client = getattr(app.state, "remote_client", None)
    board = bool(remote_client and getattr(app.state, "repository_dispatcher", None))
    for user_id, game_id, reservation_key, origin_device_id in targets:
        try:
            if board:
                await remote_client.send_ai_ladder_heartbeat(game_id, reservation_key)
            else:
                from katrain.web.core.db import run_sync_db

                await run_sync_db(
                    app.state.ai_ladder_repo.record_heartbeat,
                    user_id=user_id,
                    game_id=game_id,
                    reservation_key=reservation_key,
                    origin_device_id=origin_device_id,
                    target=app.state.ai_ladder_repo,
                )
        except Exception as exc:
            # Per game, so one unreachable game does not stop the others from reporting in.
            logging.getLogger("katrain_web").warning("ai-ladder heartbeat failed for %s: %s", game_id, exc)


async def _ai_ladder_heartbeat_loop(app: FastAPI):
    """Fixed-interval liveness for ranked games, on a timer rather than off moves.

    A player thinking for three minutes is normal, so move-driven liveness would read deep
    thought as a dead box and hand a live game to another device.

    Every failure is swallowed and the loop continues. That is deliberate and it is the whole
    reason this is its own task rather than two lines inside `_cleanup_loop`: if this loop dies,
    nothing reports an error -- the games it was holding alive simply become takeable five
    minutes later, and another device banks a loss for a game still being played. A silent stop
    here is worse than a noisy failure, so there is no path that stops it short of shutdown.
    """

    while True:
        await asyncio.sleep(AI_LADDER_HEARTBEAT_INTERVAL_SECONDS)
        try:
            await _send_ai_ladder_heartbeats(app)
        except Exception:
            logging.getLogger("katrain_web").warning("ai-ladder heartbeat sweep failed", exc_info=True)


def _get_session_or_404(manager: SessionManager, session_id: str):
    try:
        return manager.get_session(session_id)
    except KeyError as exc:
        # Otherwise the only trace is the 404 the user sees: uvicorn runs with
        # access_log=False, so a session miss is invisible in journalctl.
        logging.getLogger("katrain_web").warning("session miss: %s", session_id)
        raise HTTPException(status_code=404, detail="Session not found") from exc


SESSION_GONE_STATUS = "session_gone"


def _session_gone_reply(session_id: str) -> dict:
    """The honest reply for ending a game whose session this box has forgotten.

    It says exactly one thing - this box no longer has this game - and deliberately
    carries no `ended`, no `state` and no result. SessionManager eviction removes local
    state and stops KataGo; it does NOT end a remote game (real remote resignation is
    gateway.py:399-420, which this early return never reaches). Claiming a result would
    make the client tell the user they resigned a game that may still be running.

    Callers MUST return this before touching any ledger or broadcast. It is NOT a
    substitute for the 403 that guard_session_terminator raises when the session EXISTS
    and the caller is not a participant - merging those two would be an auth bypass.
    """
    return {"session_id": session_id, "status": SESSION_GONE_STATUS}


def _require_multiplayer_participant(session, current_user) -> None:
    """403 an anon/guest/non-participant caller trying to end a live multiplayer game.

    `resign` and `timeout` are optional-auth and (before this guard) mutated the
    game before any participant check — an anon/guest caller who merely knows a
    session id could end a live real game (R5-F2/R6-F1). Guest itself can never
    hold a player_b_id/player_w_id (guest is rejected at the lobby WebSocket, so
    it can never enter matchmaking), so `current_user is None or current_user.id
    not in (...)` covers guest the same way it covers any other non-participant.
    Non-multiplayer sessions (both player ids None) are unaffected — single-
    player/local resign stays open. Mirrors the membership checks already on
    count-request/respond and /api/multiplayer/leave.
    """
    is_multiplayer = session.player_b_id is not None or session.player_w_id is not None
    if is_multiplayer and (current_user is None or current_user.id not in (session.player_b_id, session.player_w_id)):
        raise HTTPException(status_code=403, detail="Not a participant")


def _is_guest_participant(app: FastAPI, session) -> bool:
    """Belt-and-suspenders recording guard (R2-F1 Step 5): True if either seat of
    a multiplayer session resolves to the reserved `guest` account.

    Guest can never actually reach here in practice -- it is rejected at the
    `/ws/lobby` WebSocket entry (Step 4), so it can never enter matchmaking and
    be assigned a player_b_id/player_w_id in the first place. This is a second,
    independent line of defense at the recording call-sites themselves, not the
    primary cut.
    """
    from katrain.web.core.box_sso import GUEST_USERNAME

    user_repo = getattr(app.state, "user_repo", None)
    if user_repo is None:
        return False
    for player_id in (session.player_b_id, session.player_w_id):
        if not player_id or player_id <= 0:
            continue
        user = user_repo.get_user_by_id(player_id)
        if user and user.get("username") == GUEST_USERNAME:
            return True
    return False


def _guard_platform_game_board_mutation(app: FastAPI, session_id: str) -> None:
    """Keep generic board editing off a remote platform's authoritative game."""
    gateway = getattr(app.state, "platform_gateway", None)
    if gateway and gateway.is_platform_game(session_id):
        raise HTTPException(status_code=409, detail="platform game board is controlled by the remote platform")


def _guard_online_platform_local_ending(session) -> None:
    """OGS alone decides counting, timeout and forfeits for its live game."""
    if getattr(session, "game_type", None) == "pvp_online":
        raise HTTPException(status_code=409, detail="online game result is controlled by the remote platform")
    if getattr(session, "game_type", None) == "pvp_lobby":
        raise HTTPException(status_code=409, detail="central PvP room controls the game result")


def _guard_engine_move_pending(app: FastAPI, session_id: str) -> None:
    """409 while an engine-play (Golaxy 人机对弈 genmove tunnel) move is in flight.

    The tunnel can take up to ~180s; mutating the tree underneath it (undo/redo/
    nav to a different node) makes the eventual AI reply land on the wrong node
    once it returns (review B2). Task 4's gateway also re-checks a position token
    atomically before applying, so this 409 is belt-and-suspenders, not the only
    line of defense — but it's the one that gives the user an immediate, correct
    error instead of a move silently discarded ~3 minutes later.

    Scope (fable5 裁决 2026-07-11): only this fixed endpoint set is guarded this
    iteration — undo/redo/nav/nav-mistake/nav-branch (pending-gated, called from
    here) plus /api/ai-move (unconditional — see its own handler). The rest of the
    tree-mutation surface (sgf/load, new-game, edit-game, node/*, player/swap, ...)
    is intentionally NOT guarded — kiosk engine-mode UI doesn't expose those
    actions. Full endpoint inventory + rationale:
    superpowers/tracks/kiosk-golaxy-physical-play/plan.md (基线记录).
    """
    gateway = getattr(app.state, "platform_gateway", None)
    if gateway and gateway.is_engine_move_pending(session_id):
        raise HTTPException(status_code=409, detail="engine move pending")


def _vision_needs_frames(app: FastAPI) -> bool:
    """漂移检测跟着识别线程一起停:没在下实体棋 / 监视 / 摆棋准备 / 看预览时不检测(RK3562 实测每秒 ~0.5 s CPU)。

    没有视觉服务 ⇒ 保持旧行为一直检测。摆谱直接从摄像头取帧、不经识别线程,所以摆谱期间也不检测 ——
    摆谱的 LED 引导按固定灯号点灯、不依赖摄像头几何,受影响的只有采集训练照片时的标注。
    """
    vision = getattr(app.state, "vision", None)
    return True if vision is None else vision.needs_frames()


def _set_bound_local_geometry_pause(app: FastAPI, paused: bool) -> None:
    """Pause the bound physical local game, including its first reference bootstrap."""
    vision = getattr(app.state, "vision", None)
    session_id = getattr(vision, "bound_session_id", None)
    if not session_id:
        return
    try:
        session = app.state.session_manager.get_session(session_id)
    except KeyError:
        return
    with session.lock:
        if getattr(vision, "bound_session_id", None) != session_id:
            return
        katrain = session.katrain
        controller = getattr(session, "local_confirmation_controller", None)
        game = katrain.game
        if katrain.game_type != "pvp_local" or not game or game.board_size != (19, 19):
            return
        if controller is not None:
            ready_game_id, input_mode = getattr(controller, "ready_game_id", None), getattr(controller, "input", None)
            if ready_game_id == game.game_id and input_mode == "screen":
                return
            if ready_game_id not in (None, game.game_id) or input_mode not in (None, "physical"):
                return
        katrain.set_local_geometry_paused(paused, expected_game_id=game.game_id)


async def _led_failsafe_loop(app: FastAPI, idle_timeout: float = 300.0):
    """Blackout the LED board after >5 min of inactivity (plan §2.1 Gemini 新#2).

    Prevents a Kiosk from leaving the LED lit all day if the operator walks off
    without exiting. Activity is stamped by the /led/* endpoints. (A WebSocket
    on-disconnect hook is a future refinement; the idle timer is the floor.)
    """
    log = logging.getLogger("katrain_web.led")
    cleared = False
    while True:
        try:
            await asyncio.sleep(30)
            led = getattr(app.state, "led", None)
            if not led:
                continue
            idle = time.monotonic() - getattr(app.state, "led_last_activity", time.monotonic())
            if idle > idle_timeout and not cleared:
                led.clear(strict=False)
                cleared = True
                log.info("LED idle >%.0fs — failsafe clear", idle_timeout)
            elif idle <= idle_timeout:
                cleared = False
        except asyncio.CancelledError:
            break
        except Exception as e:  # pragma: no cover - defensive
            log.debug("LED failsafe loop error: %s", e)


def _diag_log_vision_evt(log, evt: dict, n_clients: int) -> None:
    t = evt.get("type")
    data = evt.get("data", {})
    if t == "setup_progress":
        log.info(
            "[DIAG-VIS] setup_progress matched=%s/%s missing=%d extra=%d -> %d clients",
            data.get("matched"),
            data.get("total"),
            len(data.get("missing", [])),
            len(data.get("extra", [])),
            n_clients,
        )
    elif t == "vision_status":
        return  # too noisy; sent by the WS handler anyway
    else:
        log.info("[DIAG-VIS] %s data=%s -> %d clients", t, data, n_clients)


# Ambient LED brightness loop (2026-09-22). A guidance lamp's glow, measured by the vision worker on a
# bare lit point before the player places the stone (led_glow), steers the guidance brightness: at night
# full brightness shines through a white stone and it is not recognised until the lamp goes out (RK3562).
# Target in detect_led_centroid score units. Calibration anchors (green@96) scored a median 35k at 17:35,
# when white stones on lit lamps were still recognised, and 70k at 19:38, when they were not.
#
# 2026-09-24 上板实测把 60000 这个暂定值否掉了,并给锚点表添了中间的一个点。Fan 下第一手白子时
# 裸灯读数 79056 ⇒ 环按设计把亮度压到 0.87,也就是把读数带到**正好等于目标 60000** —— 白子在这个
# 读数下**认不出来**:从 10:43:32 到 10:59:01 整整 16 分钟没进检测板,`caught_up` 一直为假、
# 编排器一直挂着 lag 暂停,最后勉强认出时 `W0.45` 也只是擦着阈值过。
# ⇒ **60000 不是安全值,它是一个新的失败锚点**(35k 能认 / 60k 认不出 / 70k 认不出)。
# 取 35000:唯一被实测证明能认出来的那个读数。79056 × (√(35000/79056))² = 34962,一次读数就到位
# (步长下限 0.5 不会截断 0.665),而 0.665 远高于 MIN_GUIDANCE_SCALE=0.08,灯对人依然清楚可见。
#
# ⚠️ 这个环**只能在裸灯上测**(子压上去之后 led_glow 读的就不是灯了),所以每颗子只有一次机会调整;
# 目标定高了不会在下一帧自我纠正,而是整局卡住。宁可偏暗。
LED_GLOW_TARGET = 35000.0
LED_GLOW_DEADBAND = (0.8, 1.25)  # target / score inside this band: leave the brightness alone
LED_GLOW_STEP = (0.5, 2.0)  # one reading moves the brightness by at most these factors
# A bare lamp's glow never covers more than ~2000 px of the raw 1080p frame (full brightness, dark room);
# readings of 3000-21000 px with a low peak were a hand or the whole scene changing, not the lamp.
LED_GLOW_MAX_AREA = 2500


# 收敛之后要偏到什么程度才重新开环(ratio = target/score 落在这个区间内就继续锁着)。
# Fan 的规则 1 是「如非必要就不再变化」—— 这一对数就是「必要」的定义:读数偏到 2 倍以上才算必要。
# 没有这条,锁定之后**只有调亮一条出路**:天黑了、或者上次落盘的是个坏值,环永远回不来
# (落盘的坏值尤其致命 —— 它活过每一次重启,而仓里没有任何接口/按钮/命令行能清掉那个文件)。
LED_GLOW_RELATCH = (0.5, 2.0)
# 它和死区 (0.8, 1.25) 之间的 [0.5,0.8) ∪ (1.25,2.0] 是**有意留的空档**:锁定之后落在这里的读数
# 既不调整也不解锁,正是 Fan 那句「如非必要就不再变化」—— 不是漏了一段。

# 反光判据:灯亮之前那一帧里,这盏灯自己的 ROI 有多大比例**已经**是死白的(worker 量,见
# reference_clipped_fraction)。ROI 半径 1.5 格距(1080p 上 ≈75px ⇒ 面积 ≈17700px),而灯斑
# 450–2500px ⇒ 要盖住灯至少得占 ROI 的 2.5%。取 2%:够盖住灯,又远高于无反光时的 0。
# ⚠️ 暂定值 —— 现场还没有一次带反光的实测读数。事件里每次都带 clipped 出来,下次上板拿真数校准。
# 误判的代价被下面那条「只在已锁定时抬,且抬完就解锁」夹死在一步之内,一步是过闸验证过安全的。
LED_GLARE_CLIPPED_FRAC = 0.02
# 因反光调亮时一次抬多少。镜面反光要盖过多少完全未知,所以只抬一小步。
# ⚠️ 别照着「小步 + 下一盏灯复测」去理解它 —— **没有复测**:`_glow_pending` 在 worker 里一次消费干净
# (`cells, self._glow_pending = self._glow_pending, set()`),那盏落在反光上的灯不会被再测一次;
# 而「下一盏灯」如果干净,它的读数只回答「亮度对不对」,不回答「盖过反光了没有」。
# 所以这一步是**一次性的盲抬**,抬完就解锁让干净读数把亮度收回目标 —— 不是一个逐步逼近的过程。
# (下面 `glare and settled` 那条闸堵死的正是「连续调亮」,而那条路本来就走不通。)
LED_GLARE_BRIGHTEN_STEP = 1.25
LED_GLARE_MAX_GLOW = 50000.0
DAYLIGHT_SAFE_START_SCALE = 0.75
GUIDANCE_STATE_MAX_AGE_S = 1800.0


def _guidance_state_path(app: FastAPI):
    """引导亮度的落盘位置;没配 --hardware-vision-dir 就返回 None(不落盘,行为回到改动之前)。"""
    root = getattr(app.state, "hardware_vision_dir", None)
    return (Path(root).expanduser() / "led" / "guidance.json") if root else None


def _load_guidance_scale(app: FastAPI, log) -> None:
    """开机时把上次调好的引导亮度装回去。

    **这一步是 2026-09-24 那次故障的正主。** `LedService.__init__` 把 `_guidance_scale` 置成 1.0,
    而它从不落盘 ⇒ **每次重启引导灯都回到满亮度**。那天 10:22 重启之后,Fan 开局第一手 AI 落子,
    灯以满亮度点亮、裸灯读数 79056,白子(透光)压上去就成了一团光,16 分钟没进检测板、整局卡死。
    调亮度的环本身是好的,它只是每次重启都得从头再学一遍 —— 而「学」的代价是让用户先卡一手。
    """
    app.state.led_glow_last_active_at = None
    led = getattr(app.state, "led", None)
    path = _guidance_state_path(app)
    if led is None or path is None or not hasattr(led, "set_guidance_scale") or not path.exists():
        return
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        scale = float(saved["guidance_scale"])
        # json.loads 默认收 NaN/Infinity,而 set_guidance_scale 的 min/max 夹取对 NaN 返回下界 ——
        # 一个坏文件会静默把引导灯钉在最低亮度,人几乎看不见灯,而日志里一句异常都没有。
        if not math.isfinite(scale):
            raise ValueError(f"guidance_scale is not a finite number: {scale!r}")
        settled = bool(saved.get("settled", False))
        settled_score = float(saved.get("settled_score", 0.0) or 0.0)
        if not math.isfinite(settled_score) or settled_score < 0:
            settled_score = 0.0  # 缺/坏就当没有:反光那一步退回只受 STEP 约束,不会更危险
        mtime = path.stat().st_mtime
        age_s = max(0.0, time.time() - mtime)
        last_active_at: float | None = mtime
        if age_s > GUIDANCE_STATE_MAX_AGE_S and scale < DAYLIGHT_SAFE_START_SCALE:
            scale = DAYLIGHT_SAFE_START_SCALE
            settled = False
            settled_score = 0.0
            last_active_at = None

    except Exception as exc:  # 坏文件不该挡住开机:回落到默认亮度,像没有这个文件一样
        log.warning("Ignoring unreadable LED guidance state at %s: %s", path, exc)
        return
    led.set_guidance_scale(scale)
    app.state.led_glow_settled = settled
    app.state.led_glow_settled_score = settled_score
    app.state.led_glow_last_active_at = last_active_at
    log.info("LED guidance brightness restored: %.2f (settled=%s) from %s", led.guidance_scale, settled, path)


_guidance_persist_lock = threading.Lock()


def _write_guidance_scale_sync(path: Path, scale: float, settled: bool, settled_score: float, log) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Write via temp file + atomic replace so crash never leaves truncated JSON.
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {"guidance_scale": round(scale, 4), "settled": settled, "settled_score": round(settled_score, 1)}
            ),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except Exception as exc:  # 落盘失败不该影响这一局:亮度已经在内存里生效了
        log.warning("Could not persist LED guidance brightness to %s: %s", path, exc)


def _schedule_guidance_persist_task(app: FastAPI, loop: asyncio.AbstractEventLoop, log) -> None:
    existing = getattr(app.state, "_guidance_persist_task", None)
    if existing is not None and not existing.done():
        return

    async def _drain_persist():
        while True:
            with _guidance_persist_lock:
                pending = getattr(app.state, "_latest_guidance_persist_payload", None)
                app.state._latest_guidance_persist_payload = None
            if pending is None:
                break
            await asyncio.to_thread(_write_guidance_scale_sync, *pending, log)

    app.state._guidance_persist_task = loop.create_task(_drain_persist())


def _save_guidance_scale(app: FastAPI, scale: float, settled: bool, settled_score: float, log) -> None:
    path = _guidance_state_path(app)
    if path is None:
        return
    payload = (path, scale, settled, settled_score)
    loop = getattr(app.state, "vision_pump_loop", None)
    if loop is None or loop.is_closed():
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
    if loop is not None and loop.is_running():
        with _guidance_persist_lock:
            app.state._latest_guidance_persist_payload = payload
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is loop:
            _schedule_guidance_persist_task(app, loop, log)
            return
        try:
            loop.call_soon_threadsafe(_schedule_guidance_persist_task, app, loop, log)
            return
        except RuntimeError:
            pass
        with _guidance_persist_lock:
            pending = getattr(app.state, "_latest_guidance_persist_payload", None)
            app.state._latest_guidance_persist_payload = None
        if pending is not None:
            _write_guidance_scale_sync(*pending, log)
        return
    with _guidance_persist_lock:
        app.state._latest_guidance_persist_payload = None
    _write_guidance_scale_sync(path, scale, settled, settled_score, log)


def _adjust_led_brightness(app: FastAPI, data: dict, log) -> None:
    """一盏灯亮起时的一次读数 → 引导亮度(Fan 2026-09-24 定的四条规则)。

    1. 收敛到目标后**锁定**,之后的正常读数不再动它(「如非必要就不再变化」)。
    2. 亮度**落盘**,重启从它起步 —— 见 `_load_guidance_scale`。
    3. 灯落在**镜面反光**上、相机读不出来(`low_signal`/`no_blob`)⇒ **调亮全局**。
    4. 调亮的同时**解锁**,让后续干净读数把它收回来。

    第 3 条为什么改全局而不是只对那一个点(Fan 的裁定):**已经调好的那个全局值,本身也只是
    在未知条件下取的一次样** —— 系统没有记录第一次收敛时那盏灯底下有没有反光。把它当成可信基准、
    把反光当例外,没有依据。每次读数地位平等,新读数就该改写全局。
    第 4 条是第 3 条的必然推论:不解锁的话,一次反光就把全局调亮并**永久锁死**,之后所有位置的
    白子都认不出来,而触发条件变成「上一手正好下在反光的地方」—— 比它要修的那个故障还难查。
    """
    led = getattr(app.state, "led", None)
    if led is None or not hasattr(led, "set_guidance_scale"):
        return
    before = led.guidance_scale
    from katrain.web.core.led_service import MIN_GUIDANCE_SCALE

    score = float(data.get("score") or 0.0)
    settled = bool(getattr(app.state, "led_glow_settled", False))
    usable = bool(data.get("ok")) and score > 0 and int(data.get("area") or 0) <= LED_GLOW_MAX_AREA
    # `score <= 0` 把 `ambiguous_blobs` 排除在反光之外 —— 它是唯一带非零 score 的失败,也就是
    # **确实看见了光、只是分不清是哪一团**。那条路上 peak>=PEAK_MIN_ROI,「两帧都饱和」的不等式
    # 不成立,判据在它上面失去意义。判在 score 上而不是 reason 字符串上:reason 在失败时是常量。
    glare = not data.get("ok") and score <= 0 and float(data.get("clipped") or 0.0) >= LED_GLARE_CLIPPED_FRAC
    transport_ok = bool(led.is_connected()) if callable(getattr(led, "is_connected", None)) else True
    board_ok = (led.is_board_connected() is not False) if callable(getattr(led, "is_board_connected", None)) else True
    led_connected = transport_ok and board_ok
    now = time.time()
    last_active = getattr(app.state, "led_glow_last_active_at", None)
    is_stale_gap = last_active is not None and (now - float(last_active)) > GUIDANCE_STATE_MAX_AGE_S
    row_val, col_val = data.get("row"), data.get("col")
    valid_coord = row_val is not None and col_val is not None
    coord = (int(row_val), int(col_val)) if valid_coord else None
    dim_miss = (
        (not usable)
        and (not glare)
        and score <= 0
        and str(data.get("reason") or "") in {"low_signal", "no_blob"}
        and int(data.get("area") or 0) <= LED_GLOW_MAX_AREA
        and valid_coord
        and led_connected
    )
    ratio = LED_GLOW_TARGET / score if score > 0 else 0.0
    after, now_settled, why = before, settled, "no-op"

    if glare and settled:
        app.state.led_consecutive_unusable = 0
        app.state.led_last_unusable_coord = None
        app.state.led_glow_last_active_at = now
        # 规则 3+4:这盏灯落在镜面反光上,相机看不见它 ⇒ 调亮**全局**并**解锁**。
        # `and settled` 是承重的:抬完就解锁 ⇒ **一次收敛之后最多只抬一次**,棘轮在结构上不可能存在。
        # 没有它:0.665 →1.25→ 0.831 →1.25→ 1.00,两次误判就回到 09-24 那个卡死 16 分钟的亮度并落盘,
        # 而 led_glow 只在有新灯点亮时才产生(worker `lit - self._lit_points`)⇒ 白子认不出就没有下一个
        # 读数 ⇒ 环再也下不来。此时 `before` 必然就是收敛值。
        # 步长按**收敛时那次实测读数**封顶,不按目标值:死区允许收敛在 43750,从那里抬满 1.25 步
        # 会到 68359,越过 60000 那条线。glow ~ brightness² ⇒ 读数抬到天花板对应的亮度比是开平方。
        settled_score = float(getattr(app.state, "led_glow_settled_score", 0.0) or 0.0)
        headroom = (LED_GLARE_MAX_GLOW / settled_score) ** 0.5 if settled_score > 0 else LED_GLARE_BRIGHTEN_STEP
        after = min(1.0, before * min(LED_GLARE_BRIGHTEN_STEP, max(1.0, headroom)))
        now_settled = False
        why = "glare"
    elif not usable:
        if dim_miss and before < DAYLIGHT_SAFE_START_SCALE:
            if is_stale_gap:
                after = DAYLIGHT_SAFE_START_SCALE
                now_settled = False
                why = "stale-dim-boost"
                app.state.led_consecutive_unusable = 0
                app.state.led_last_unusable_coord = None
                app.state.led_glow_last_active_at = now
            else:
                if coord != getattr(app.state, "led_last_unusable_coord", None):
                    app.state.led_last_unusable_coord = coord
                    app.state.led_consecutive_unusable = int(getattr(app.state, "led_consecutive_unusable", 0)) + 1
                if int(getattr(app.state, "led_consecutive_unusable", 0)) >= 2:
                    after = DAYLIGHT_SAFE_START_SCALE
                    now_settled = False
                    why = "dim-unusable-boost"
                    app.state.led_consecutive_unusable = 0
                    app.state.led_last_unusable_coord = None
                    app.state.led_glow_last_active_at = now
                else:
                    why = "unusable"
        else:
            # 手挡住了 / 灯没亮 / 串口掉线 / 两团光分不清:不是反光,什么都不做。
            # 还在收敛途中撞上反光也走这里 —— 手上还没有一个「调好了的值」可以往上抬一步。
            app.state.led_consecutive_unusable = 0
            app.state.led_last_unusable_coord = None
            why = "glare-unsettled" if glare else "unusable"
    else:
        app.state.led_consecutive_unusable = 0
        app.state.led_last_unusable_coord = None
        app.state.led_glow_last_active_at = now
        effective_settled = False if (is_stale_gap and before < DAYLIGHT_SAFE_START_SCALE) else settled
        if effective_settled and LED_GLOW_RELATCH[0] <= ratio <= LED_GLOW_RELATCH[1]:
            why = "settled"  # 规则 1:调好了,小偏差就别再动它
        else:
            if LED_GLOW_DEADBAND[0] <= ratio <= LED_GLOW_DEADBAND[1]:
                now_settled = True  # 落进死区 = 收敛完成,从此锁定
                why = "converged"
            else:
                # The glow grows faster than the brightness (the lit patch widens as well; ~brightness^2 on the
                # RK3562), so step by the square root of the ratio: stepping by the ratio itself overshot every
                # time. One reading per lamp, taken as it comes on: re-measuring the same lamp at each new
                # brightness swung it bright/dim/bright, and later readings caught the stone already on it.
                step = min(LED_GLOW_STEP[1], max(LED_GLOW_STEP[0], ratio**0.5))
                after = min(1.0, max(MIN_GUIDANCE_SCALE, before * step))
                now_settled = False  # 偏到 RELATCH 之外 = 条件真的变了,重新开环
                why = "reopened" if effective_settled else "converging"
    log.info(
        "LED glow at (%s,%s): ok=%s reason=%s clipped=%.3f score=%.0f peak=%s area=%s "
        "-> guidance brightness %.2f -> %.2f (%s, target %.0f, settled %s -> %s)",
        data.get("row"),
        data.get("col"),
        data.get("ok"),
        data.get("reason") or "-",
        float(data.get("clipped") or 0.0),  # 反光判据的实测值:LED_GLARE_CLIPPED_FRAC 还是暂定的,靠它校准
        score,
        data.get("peak"),
        data.get("area"),
        before,
        after,
        why,
        LED_GLOW_TARGET,
        settled,
        now_settled,
    )
    changed = abs(after - before) >= 0.02
    if changed:
        led.set_guidance_scale(after)  # the waiting lamp shows the new brightness at once
    if changed or now_settled != settled:
        app.state.led_glow_settled = now_settled
        # 收敛时那次读数要记下来:下次撞上反光,盲抬那一步的上限得按它算,不能按目标值算
        # (死区允许收敛在 43750,按目标值算会抬过 60000 那条线)。
        if now_settled:
            app.state.led_glow_settled_score = score
        elif after > before:
            app.state.led_glow_settled_score = 0.0
        # 落盘的是**生效后**的值(set_guidance_scale 会把它夹进 [MIN,1]),不是我们算出来的那个 ——
        # 存一个从没真正生效过的数字,下次开机就从它起步,等于把一个没验证过的亮度当成学习结果。
        _save_guidance_scale(
            app, led.guidance_scale, now_settled, float(getattr(app.state, "led_glow_settled_score", 0.0) or 0.0), log
        )


def _build_vision_status_payload(app: FastAPI, vision: Any) -> dict[str, Any]:
    """Build the JSON-safe /ws/vision status snapshot payload for diff comparison."""
    led = getattr(app.state, "led", None)
    is_board_connected = getattr(led, "is_board_connected", None)
    led_connected = is_board_connected() if callable(is_board_connected) else None
    latest = getattr(vision, "_latest_status", None)
    return _json_safe(
        {
            "type": "vision_status",
            "data": {
                "camera_connected": getattr(vision, "camera_status", None) == "connected",
                "pose_locked": getattr(vision, "pose_lock_status", None) == "locked",
                "sync_state": getattr(vision, "sync_state", "idle"),
                "bound_session_id": getattr(vision, "bound_session_id", None),
                "recognition_ready": bool(getattr(latest, "recognition_ready", False)),
                "led_connected": led_connected,
            },
        }
    )


async def _await_or_timeout(awaitable, timeout: float):
    """Await an awaitable with a timeout without swallowing outer cancellation on Python 3.11."""
    task = asyncio.create_task(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if done:
            return True, task.result()
        task.cancel()
        await asyncio.wait({task})
        if not task.cancelled():
            return True, task.result()
        return False, None
    except BaseException:
        if not task.done():
            task.cancel()
        elif not task.cancelled():
            task.exception()
        raise


def _notify_vision_pump(app: FastAPI) -> None:
    """Wake _vision_event_pump from any thread when the vision worker queues an event."""
    wake = getattr(app.state, "vision_pump_wake", None)
    loop = getattr(app.state, "vision_pump_loop", None)
    if wake is None or loop is None or loop.is_closed():
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        wake.set()
        return
    try:
        loop.call_soon_threadsafe(wake.set)
    except RuntimeError:
        pass


async def _vision_event_pump(app: FastAPI):
    """Sole consumer of the vision worker event queue — see vision_pump docstring."""
    from katrain.web.core.vision_pump import is_stale_illegal_change, route_vision_attention, route_vision_event

    log = logging.getLogger("katrain_web.vision")
    while True:
        try:
            wake = getattr(app.state, "vision_pump_wake", None)
            if wake is not None:
                wake.clear()
            vision = getattr(app.state, "vision", None)
            if vision:
                gate = getattr(app.state, "hardware_recovery_gate", None)
                use = gate.try_use() if gate is not None else nullcontext()
                if use is not None:
                    with use:
                        for evt in vision.poll_events():
                            if (
                                isinstance(evt, dict)
                                and evt.get("type")
                                in {"illegal_change", "ambiguous_stone", "capture_pending", "move_pending"}
                                and vision.bound_session_id
                            ):
                                try:
                                    local_state = (
                                        app.state.session_manager.get_session(vision.bound_session_id).last_state or {}
                                    )
                                except KeyError:
                                    local_state = {}
                                if local_state.get("game_type") == "pvp_local" and not local_state.get(
                                    "awaiting_count"
                                ):
                                    continue
                            if isinstance(evt, dict) and evt.get("type") == "led_glow":
                                _adjust_led_brightness(app, evt.get("data") or {}, log)
                                continue
                            if (
                                isinstance(evt, dict)
                                and evt.get("type") == "illegal_change"
                                and vision.bound_session_id
                            ):
                                try:
                                    state = app.state.session_manager.get_session(vision.bound_session_id).last_state
                                except KeyError:
                                    state = None
                                if is_stale_illegal_change(evt, state):
                                    log.info(
                                        "Suppressed stale vision mismatch already present in game: %s", evt.get("data")
                                    )
                                    continue
                            if isinstance(evt, dict):
                                _diag_log_vision_evt(log, evt, len(app.state.vision_ws_clients))
                                route_vision_attention(
                                    evt,
                                    getattr(app.state, "physical_play", None),
                                    bound=bool(vision.bound_session_id),
                                )
                            gate = getattr(app.state, "hardware_recovery_gate", None)
                            if gate is not None and gate.active:
                                continue
                            route_vision_event(
                                evt,
                                [_VisionGenerationQueue(queue, gate) for queue in app.state.vision_ws_clients.values()],
                                app.state.vision_move_queue,
                                bound=bool(vision.bound_session_id),
                            )
            if wake is not None:
                await _await_or_timeout(wake.wait(), timeout=0.1)
            else:
                await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("vision event pump error")
            await asyncio.sleep(1.0)


class _VisionGenerationQueue:
    def __init__(self, queue, gate):
        self.queue, self.gate = queue, gate

    def put_nowait(self, payload):
        self.queue.put_nowait((self.gate.generation, payload) if self.gate is not None else payload)


async def _send_vision_generation_item(app, websocket, item):
    gate = getattr(app.state, "hardware_recovery_gate", None)
    if gate is None:
        await websocket.send_json(_json_safe(item))
        return
    if not isinstance(item, tuple) or len(item) != 2:
        return
    generation, payload = item
    use = gate.try_use() if gate is not None else nullcontext()
    if use is None:
        return
    with use:
        if gate is not None and generation != gate.generation:
            return
        await websocket.send_json(_json_safe(payload))


def _session_owner(app: FastAPI, session):
    """Resolve the session owner for terminal paths without an HTTP user."""
    user_id = getattr(session, "user_id", None)
    repo = getattr(app.state, "user_repo", None)
    if user_id is None or repo is None:
        return None
    row = repo.get_user_by_id(user_id)
    return User(**row) if row else None


def _user_seat(players_info, game_type):
    """这一局里「这个用户」坐哪一方('B' / 'W'),写进 `user_games.user_color`。

    **两边都是人(面对面)或都不是人 ⇒ None。** 面对面那一局没有「你」这一方,硬挑一方出来记,
    成长屏的胜率就开始编;平台引擎局两个座位都不标 human,它的执色由
    `_record_platform_engine_game` 显式给。
    """
    if game_type == "pvp_local":
        return None
    seats = [bw for bw, info in players_info.items() if getattr(info, "human", False)]
    return seats[0] if len(seats) == 1 else None


async def _record_platform_engine_game(session, app: FastAPI, user) -> None:
    """Record a completed platform engine game through the AI-game ledger."""
    from katrain.web.platforms.gateway import is_platform_engine_session

    if not is_platform_engine_session(session) or user is None:
        return
    result = session.katrain.game.end_result
    if not result:
        return
    record = globals().get("_RECORD_FN")
    if record is None:
        return
    players = session.katrain.players_info
    names = {"B": players["B"].name or "", "W": players["W"].name or ""}
    human_color = "W" if session.katrain.platform_engine_color == "B" else "B"
    names[human_color] = user.username
    # Only this trusted platform-engine path reads KTP; imported SGFs never
    # acquire played-game classification or authority from their metadata.
    platform = session.katrain.game.root.get_property("KTP")
    await record(
        session,
        app,
        user,
        result,
        data_overrides={
            "source": "play_ai",
            "platform": platform if platform in ("golaxy", "ogs", "fox") else None,
            "player_black": names["B"],
            "player_white": names["W"],
            # 人坐的是引擎的另一边。两个座位都不标 human,这里是唯一知道这件事的地方。
            "user_color": human_color,
        },
    )


async def _record_platform_engine_game_off_request(session, app: FastAPI) -> None:
    """Record a terminal platform engine game for its session owner."""
    await _record_platform_engine_game(session, app, _session_owner(app, session))


async def _record_ogs_online_game(session, ctx, result: str, app: FastAPI) -> bool:
    """Persist one OGS result to the user's game library, including board mode."""
    import uuid

    user = _session_owner(app, session)
    record = globals().get("_RECORD_FN")
    if user is None or record is None or getattr(session, "game_type", None) != "pvp_online":
        return False
    opponent = getattr(getattr(ctx, "remote_session", None), "opponent", None)
    opponent_name = getattr(opponent, "username", None) or "OGS 对手"
    names = {ctx.my_color: user.username, ("W" if ctx.my_color == "B" else "B"): opponent_name}
    root = session.katrain.game.root
    root.set_property("PB", names["B"])
    root.set_property("PW", names["W"])
    # A stable 32-character id keeps retry and cloud sync idempotent while
    # allowing both local users in the same remote OGS game to save a copy.
    local_game_id = uuid.uuid5(uuid.NAMESPACE_URL, f"ogs:{session.user_id}:{ctx.remote_game_id}").hex
    await record(
        session,
        app,
        user,
        result,
        data_overrides={
            "id": local_game_id,
            "source": "play_human",
            "platform": ctx.platform,
            "player_black": names["B"],
            "player_white": names["W"],
            "user_color": ctx.my_color,
        },
    )
    return getattr(session, "_recorded", False) is True


def _apply_engine_recovery_outcome(
    app: FastAPI, manager, session_id: str, game_id: str, coords, reason: str, detail: str
) -> bool:
    """Task 7 (review B5/M1/M4/m2): run one gateway failure through
    app.state.engine_recovery's bounded-retry episode tracker; returns whether the
    caller should re-arm detection (push the expected board again so the stone
    retries). At the attempts threshold this additionally hands the physical-play
    orchestrator into its engine_error pause state and broadcasts
    physical_engine_error to the session — detection then stays paused server-side
    (the orchestrator pauses the vision worker), so the caller must NOT re-arm
    (closes gap G3: a stuck physical stone retrying the tunnel forever)."""
    tracker = getattr(app.state, "engine_recovery", None)
    if tracker is None:  # e.g. board mode / a test app that never wired one up
        return True
    outcome = tracker.on_failure(game_id=game_id, coords=coords, reason=reason, detail=detail)
    if outcome.enter_engine_error:
        episode = outcome.episode
        orchestrator = getattr(app.state, "physical_play", None)
        if orchestrator is not None:
            orchestrator.enter_engine_error(coords, episode.recovery_token)
        manager.broadcast_to_session(
            session_id,
            {
                "type": "physical_engine_error",
                "col": coords[0],
                "row": coords[1],
                "attempts": episode.count,
                "detail": episode.detail,
                "recovery_token": episode.recovery_token,
            },
        )
    return outcome.rearm


@dataclass(frozen=True)
class _PhysicalValidationResult:
    ok: bool
    reason: str
    detail: str
    node_id: int | None = None
    live_turn: str | None = None
    observed_seq: int = 0


def _session_board_size(session) -> int:
    katrain = getattr(session, "katrain", None)
    game = getattr(katrain, "game", None)
    bsize = getattr(game, "board_size", None)
    if isinstance(bsize, tuple) and bsize:
        return int(bsize[0])
    state = (getattr(session, "last_state", None) or {}) if hasattr(session, "last_state") else {}
    raw_size = state.get("board_size")
    if isinstance(raw_size, (list, tuple)) and raw_size:
        return int(raw_size[0])
    return 19


def _session_owner_ids(session) -> set[int]:
    return {
        uid
        for uid in (
            getattr(session, "owner_user_id", None),
            getattr(session, "user_id", None),
            getattr(session, "player_b_id", None),
            getattr(session, "player_w_id", None),
        )
        if isinstance(uid, int) and not isinstance(uid, bool)
    }


def _read_live_node_and_turn(session, *, log=None, fail_on_turn_error: bool = False) -> tuple[int | None, str | None]:
    """Read authoritative ``(current_node_id, next_player)`` while holding ``session.lock`` / ``ai_ladder_commit_lock``."""
    if getattr(session, "game_type", None) == "pvp_lobby":
        mirror_state = getattr(session, "last_state", None) or {}
        turn = mirror_state.get("player_to_move")
        return mirror_state.get("current_node_id"), turn if turn in ("B", "W") else None

    katrain = getattr(session, "katrain", None)
    game = getattr(katrain, "game", None)
    current_node = getattr(game, "current_node", None) if game is not None else None
    node_id = id(current_node) if current_node is not None else None
    if node_id is None and callable(getattr(katrain, "get_state", None)):
        state = katrain.get_state() or {}
        if isinstance(state, dict):
            node_id = state.get("current_node_id")

    live_turn = None
    next_fn = getattr(katrain, "next_player_to_move", None)
    if callable(next_fn):
        try:
            live_turn = next_fn()
        except Exception as exc:
            if fail_on_turn_error:
                raise
            if log is not None:
                log.warning(
                    "L0b live-turn re-check disabled: next_player_to_move() raised — "
                    "continuing WITHOUT the live turn re-check",
                    exc_info=exc,
                )
            live_turn = None
    elif current_node is not None:
        live_turn = getattr(current_node, "next_player", None)

    if live_turn not in ("B", "W") and not callable(next_fn):
        cached_turn = (getattr(session, "last_state", None) or {}).get("player_to_move")
        if cached_turn in ("B", "W"):
            live_turn = cached_turn
    elif live_turn not in ("B", "W"):
        live_turn = None
    return node_id, live_turn


def _resolve_submission_player(session, expected_color: str | None) -> str:
    if expected_color in ("B", "W"):
        return expected_color
    session_lock = getattr(session, "lock", None)
    lock = session_lock if session_lock is not None else nullcontext()
    katrain = getattr(session, "katrain", None)
    ai_lock = getattr(katrain, "ai_ladder_commit_lock", None)
    inner = ai_lock if ai_lock is not None else nullcontext()
    with lock, inner:
        _, live_turn = _read_live_node_and_turn(session)
    if live_turn in ("B", "W"):
        return live_turn
    cached = (getattr(session, "last_state", None) or {}).get("player_to_move")
    return cached if cached in ("B", "W") else "B"


def _gateway_supports_expected_guards(method) -> bool:
    try:
        params = inspect.signature(method).parameters
    except (TypeError, ValueError):
        return False
    return "expected_node_id" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


async def _call_gateway_play(
    gateway, session_id: str, col: int, row: int, user_id: int, *, expected_node_id=None, expected_color=None
):
    if _gateway_supports_expected_guards(gateway.play_move):
        return await gateway.play_move(
            session_id,
            col,
            row,
            user_id=user_id,
            expected_node_id=expected_node_id,
            expected_color=expected_color,
        )
    return await gateway.play_move(session_id, col, row, user_id=user_id)


async def _call_gateway_pass(gateway, session_id: str, user_id: int, *, expected_node_id=None, expected_color=None):
    if _gateway_supports_expected_guards(gateway.pass_move):
        return await gateway.pass_move(
            session_id,
            user_id=user_id,
            expected_node_id=expected_node_id,
            expected_color=expected_color,
        )
    return await gateway.pass_move(session_id, user_id=user_id)


def _read_vision_observation(vision):
    """Return ``(uses_details_contract, details_dict_or_none, error_or_none)``."""
    from katrain.vision.service import VisionService

    if vision is None:
        return False, None, None
    details_fn = getattr(vision, "get_board_observation_details", None)
    instance_dict = getattr(vision, "__dict__", {})
    legacy_patched_service = (
        isinstance(vision, VisionService)
        and "get_board_observation" in instance_dict
        and "get_board_observation_details" not in instance_dict
    )
    if callable(details_fn) and not legacy_patched_service:
        try:
            details = details_fn()
        except Exception as exc:
            return True, None, exc
        if isinstance(details, dict):
            return True, details, None
    obs_fn = getattr(vision, "get_board_observation", None)
    if callable(obs_fn):
        try:
            board, seq = obs_fn()
        except Exception as exc:
            return False, None, exc
        return False, {"board": board, "observation_seq": int(seq or 0), "frame_usable": True}, None
    return False, None, None


def _is_two_human_local_session(session, *, fail_closed: bool) -> bool:
    """Return True only for local two-human free/pvp_local sessions with no AI seat."""
    if fail_closed or session is None:
        return False
    katrain = getattr(session, "katrain", None)
    game_types = {
        getattr(session, "game_type", None),
        getattr(katrain, "game_type", None),
    }
    if game_types & {"pvp_online", "pvp_lobby", "ranked", "rated", "ai_ladder_ranked"}:
        return False
    if getattr(session, "player_b_id", None) is not None or getattr(session, "player_w_id", None) is not None:
        return False
    if getattr(katrain, "platform_engine_color", None) in ("B", "W"):
        return False
    players_info = getattr(katrain, "players_info", None)
    if not isinstance(players_info, dict):
        players_info = (getattr(session, "last_state", None) or {}).get("players_info")
    if not isinstance(players_info, dict) or "B" not in players_info or "W" not in players_info:
        return False
    for bw in ("B", "W"):
        seat = players_info[bw]
        if isinstance(seat, dict):
            if seat.get("player_type") != "player:human" or seat.get("ai") is True or seat.get("human") is False:
                return False
        elif (
            not bool(getattr(seat, "human", False))
            or bool(getattr(seat, "ai", False))
            or getattr(seat, "player_type", "player:human") != "player:human"
        ):
            return False
    return True


def _validate_physical_submission(
    app: FastAPI,
    vision,
    session_id: str,
    session,
    row: int,
    col: int,
    color: int | str,
    *,
    expected_node_id: int | None = None,
    expected_color: str | None = None,
    fail_closed: bool = True,
    binding_epoch: int | None = None,
    expected_revision: int | None = None,
    move_seq: int = 0,
    require_observed: bool = False,
    source_current=None,
    conflict_id: str | None = None,
    log=None,
) -> _PhysicalValidationResult:
    """Shared guard for poller-confirmed moves, review confirmations, and vision-sourced /api/move."""
    from katrain.vision.service import VisionService
    from katrain.vision.sync import game_state_stones_to_board
    from katrain.web.core.move_validation import validate_physical_parent_board

    color_num = 1 if color in (1, "B") else 2
    color_player = "B" if color_num == 1 else "W"

    if source_current is not None and not source_current():
        return _PhysicalValidationResult(False, "source_stale", "Vision binding source changed")

    if vision is None:
        if require_observed:
            return _PhysicalValidationResult(False, "vision_unavailable", "Vision service is unavailable")
    else:
        if (isinstance(vision, VisionService) or hasattr(vision, "bound_session_id") or require_observed) and getattr(
            vision, "bound_session_id", None
        ) != session_id:
            return _PhysicalValidationResult(False, "vision_unbound", "Vision is not bound to this session")
        if binding_epoch is not None and binding_epoch != 0:
            actual_epoch = getattr(vision, "binding_epoch", None)
            if actual_epoch is not None and actual_epoch != binding_epoch:
                return _PhysicalValidationResult(False, "stale_binding", "Vision binding epoch changed")
        if expected_revision is not None and (binding_epoch or isinstance(vision, VisionService)):
            actual_rev = getattr(vision, "expected_revision", None)
            if actual_rev is not None and actual_rev != expected_revision:
                return _PhysicalValidationResult(False, "stale_revision", "Vision expected revision changed")

    uses_details, details, obs_err = _read_vision_observation(vision)

    orchestrator = getattr(app.state, "physical_play", None)
    orch_session_id = getattr(orchestrator, "_session_id", None) if orchestrator is not None else None
    orch_matches = orchestrator is not None and (
        (not hasattr(orchestrator, "_session_id")) or orch_session_id in (None, session_id)
    )
    if orch_matches and (fail_closed or uses_details or require_observed):
        if getattr(orchestrator, "board_caught_up", True) is False:
            return _PhysicalValidationResult(
                False, "board_not_caught_up", "Physical board has not caught up with the digital game yet"
            )

    if obs_err is not None:
        if uses_details or require_observed:
            return _PhysicalValidationResult(
                False, "observation_unusable", f"Failed to read board observation: {obs_err}"
            )
        if log is not None:
            log.warning(
                "L0a presence re-check disabled: get_board_observation() raised — "
                "submitting move col=%d row=%d WITHOUT the vanished-stone re-check",
                col,
                row,
                exc_info=obs_err,
            )
        details = None

    if vision is not None and conflict_id is not None:
        if not uses_details or details is None:
            refresh_fn = getattr(vision, "refresh_status", None)
            if callable(refresh_fn):
                try:
                    refresh_fn()
                except Exception:
                    pass
        active_cid = details.get("conflict_id") if isinstance(details, dict) else None
        if active_cid is None:
            status = getattr(vision, "_latest_status", None)
            active_cid = getattr(status, "conflict_id", None)
        if active_cid is not None and active_cid != conflict_id:
            return _PhysicalValidationResult(False, "stale_conflict", "Conflict state has changed")

    observed_raw = details.get("board") if details is not None else None
    observed_seq = int(details.get("observation_seq", 0) or 0) if details is not None else 0
    frame_usable = bool(details.get("frame_usable", False)) if details is not None else False
    frame_unusable_reason = str(details.get("frame_unusable_reason", "") or "") if details is not None else ""
    strict_observation = uses_details or require_observed
    motion_race_allowed = (
        details is not None
        and (not frame_usable)
        and frame_unusable_reason == "motion"
        and move_seq > 0
        and observed_seq == move_seq
        and details.get("sync_state") not in ("board_lost", "degraded", "unbound", "calibrating", "setup_in_progress")
    )

    if strict_observation:
        if details is None or (not frame_usable and not motion_race_allowed):
            return _PhysicalValidationResult(
                False, "observation_unusable", "Camera observation frame is not usable", observed_seq=observed_seq
            )
        if observed_raw is None:
            return _PhysicalValidationResult(
                False, "observation_unusable", "No detected board observation available", observed_seq=observed_seq
            )

    observed_np = None
    if observed_raw is not None:
        try:
            observed_np = np.asarray(observed_raw, dtype=int)
            if observed_np.ndim != 2:
                raise ValueError("observed board must be 2D")
            cell_val = int(observed_np[row, col])
        except (IndexError, TypeError, ValueError) as exc:
            if strict_observation:
                return _PhysicalValidationResult(
                    False,
                    "observation_unusable",
                    f"Unreadable observed board: {exc}",
                    observed_seq=observed_seq,
                )
            observed_np = None
        else:
            if strict_observation:
                if cell_val == 0:
                    return _PhysicalValidationResult(
                        False,
                        "stone_missing",
                        "Stone not observed at target intersection",
                        observed_seq=observed_seq,
                    )
                if cell_val != color_num:
                    return _PhysicalValidationResult(
                        False,
                        "wrong_color",
                        "Observed stone color does not match move color",
                        observed_seq=observed_seq,
                    )
            elif move_seq > 0 and observed_seq > move_seq and cell_val == 0:
                return _PhysicalValidationResult(
                    False,
                    "stone_missing",
                    f"Observation {observed_seq} shows no stone at target cell",
                    observed_seq=observed_seq,
                )

    # Lock order invariant: ALWAYS acquire session.lock BEFORE ai_ladder_commit_lock.
    session_lock = getattr(session, "lock", None)
    lock = session_lock if session_lock is not None else nullcontext()
    katrain = getattr(session, "katrain", None)
    ai_lock = getattr(katrain, "ai_ladder_commit_lock", None)
    inner_lock = ai_lock if ai_lock is not None else nullcontext()

    with lock, inner_lock:
        if source_current is not None and not source_current():
            return _PhysicalValidationResult(
                False, "source_stale", "Vision binding source changed", observed_seq=observed_seq
            )
        try:
            live_node_id, live_turn = _read_live_node_and_turn(session, log=log, fail_on_turn_error=strict_observation)
        except Exception as exc:
            return _PhysicalValidationResult(
                False, "turn_unreadable", f"Failed to read live turn: {exc}", observed_seq=observed_seq
            )

        if expected_node_id is not None and (live_node_id is None or live_node_id != expected_node_id):
            return _PhysicalValidationResult(
                False,
                "stale_node",
                "Game position changed; confirmation is stale",
                node_id=live_node_id,
                live_turn=live_turn,
                observed_seq=observed_seq,
            )

        if expected_color is not None and live_turn in ("B", "W") and live_turn != expected_color:
            return _PhysicalValidationResult(
                False,
                "wrong_color",
                f"Expected turn {live_turn}, got {expected_color}",
                node_id=live_node_id,
                live_turn=live_turn,
                observed_seq=observed_seq,
            )

        if live_turn in ("B", "W") and live_turn != color_player:
            return _PhysicalValidationResult(
                False,
                "not_your_turn",
                f"Out of turn (expects {live_turn})",
                node_id=live_node_id,
                live_turn=live_turn,
                observed_seq=observed_seq,
            )

        game = None if getattr(session, "game_type", None) == "pvp_lobby" else getattr(katrain, "game", None)
        if (
            observed_np is not None
            and game is not None
            and isinstance(getattr(game, "board_size", None), tuple)
            and callable(getattr(game, "_validate_move_and_update_chains", None))
            and (strict_observation or (frame_usable and int(observed_np[row, col]) != 0))
        ):
            board_size = int(game.board_size[0])
            if hasattr(game, "stones"):
                stones = [[s.player, list(s.coords)] for s in game.stones]
            elif callable(getattr(katrain, "get_state", None)):
                stones = (katrain.get_state() or {}).get("stones", [])
            else:
                stones = []
            expected_board = game_state_stones_to_board(stones, board_size)
            parent_res = validate_physical_parent_board(
                game,
                expected_board,
                observed_np,
                row,
                col,
                color_num,
                allow_opposite_extra=_is_two_human_local_session(session, fail_closed=fail_closed),
            )
            if not parent_res.ok:
                return _PhysicalValidationResult(
                    False,
                    parent_res.reason,
                    f"Physical parent board validation failed: {parent_res.reason}",
                    node_id=live_node_id,
                    live_turn=live_turn,
                    observed_seq=observed_seq,
                )

    return _PhysicalValidationResult(
        True,
        "ok",
        "ok",
        node_id=live_node_id,
        live_turn=live_turn,
        observed_seq=observed_seq,
    )


async def submit_physical_review_move(
    app: FastAPI,
    session_id: str,
    coords: list[int] | tuple[int, int],
    *,
    expected_node_id: int | None = None,
    expected_color: str | None = None,
    source: str = "vision_conflict_select",
    user_id: int = 0,
    current_user=None,
    binding_epoch: int | None = None,
    expected_revision: int | None = None,
    observation_seq: int | None = None,
    conflict_id: str | None = None,
) -> dict:
    """Unified manual review confirmation entry sharing the physical submission guard."""
    from katrain.web.platforms.gateway import PlatformMoveRejectedError, is_platform_engine_session

    manager = getattr(app.state, "session_manager", None)
    if manager is None:
        raise HTTPException(status_code=503, detail="Session manager not available")
    session = _get_session_or_404(manager, session_id)

    if getattr(getattr(session, "katrain", None), "game_type", None) == "pvp_local":
        raise HTTPException(status_code=409, detail="Local games require /api/local/confirm")

    if is_ai_ladder_ranked_session(session):
        guard_ai_ladder_ranked_human_action(session, current_user, "review-confirm")
        await _guard_ai_ladder_cloud_active(app, session, current_user)
        guard_ranked_vision_binding(session, getattr(app.state, "ranked_vision_binding", None), "review-confirm")
    elif current_user is not None:
        owner_ids = _session_owner_ids(session)
        if owner_ids and current_user.id not in owner_ids:
            raise HTTPException(status_code=403, detail="review confirm is restricted to a session participant")

    if len(coords) != 2:
        raise HTTPException(status_code=400, detail="coords must be [col, row]")
    col, gtp_row = int(coords[0]), int(coords[1])
    board_size = _session_board_size(session)
    if not (0 <= col < board_size and 0 <= gtp_row < board_size):
        raise HTTPException(status_code=400, detail="Move coordinates out of bounds")
    vr, vc = board_size - 1 - gtp_row, col

    vision = getattr(app.state, "vision", None)
    gateway = getattr(app.state, "platform_gateway", None)
    is_pvp_lobby = getattr(session, "game_type", None) == "pvp_lobby"
    is_platform_or_engine = bool(
        gateway and (gateway.is_platform_game(session_id) or is_platform_engine_session(session))
    )
    is_ranked = is_ai_ladder_ranked_session(session)
    fail_closed = is_platform_or_engine or is_pvp_lobby or is_ranked

    move_player = _resolve_submission_player(session, expected_color)
    color_num = 1 if move_player == "B" else 2
    validation = _validate_physical_submission(
        app,
        vision,
        session_id,
        session,
        vr,
        vc,
        color_num,
        expected_node_id=expected_node_id,
        expected_color=expected_color,
        fail_closed=fail_closed,
        binding_epoch=binding_epoch,
        expected_revision=expected_revision,
        move_seq=int(observation_seq or 0),
        require_observed=True,
        conflict_id=conflict_id,
        log=logging.getLogger("katrain_web.vision"),
    )
    if not validation.ok:
        raise HTTPException(status_code=409, detail=validation.detail)

    effective_node_id = expected_node_id if expected_node_id is not None else validation.node_id

    bridge = getattr(app.state, "pvp_box_bridge", None)
    if bridge is not None and is_pvp_lobby:
        from katrain.web.core.pvp_box_bridge import PvpBoxAuthError, PvpBoxRemoteError

        orchestrator = getattr(app.state, "physical_play", None)
        if getattr(orchestrator, "remote_disconnected", False) is True:
            raise HTTPException(status_code=409, detail="Central PvP room is disconnected")
        generation = app.state.box_sso.active_generation
        room = bridge.rooms.for_local(generation, session_id)
        if room is None or move_player != room.my_color:
            raise HTTPException(status_code=409, detail="PvP room or color changed")
        box_source = (
            capture_vision_source(vision, session_id, session),
            session,
            binding_game_identity(session),
            generation,
            room,
        )
        try:
            payload = await bridge.forward_move(generation, session_id, coords=[col, gtp_row])
        except PvpBoxAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except PvpBoxRemoteError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            raise HTTPException(status_code=exc.response.status_code, detail=exc.response.text) from exc
        state = _apply_pvp_box_state(app, session_id, payload["state"], source=box_source)
        manager.broadcast_to_session(session_id, {"type": "game_update", "state": state})
        return {"ok": True, "session_id": session_id, "state": state, "source": source}

    def _flush_expected_and_conflict(*, game_ended: bool = False) -> None:
        orchestrator = getattr(app.state, "physical_play", None)
        orch_source = getattr(orchestrator, "binding_source", None) if orchestrator is not None else None
        orch_session_id = (
            getattr(orch_source, "session_id", getattr(orchestrator, "_session_id", session_id))
            if orch_source is not None
            else None
        )
        vision_bound = vision is not None and getattr(vision, "bound_session_id", None) == session_id
        if orch_source is not None and orch_session_id == session_id:
            orchestrator.on_game_state(None, source=orch_source)
            if game_ended and vision_bound:
                resample = getattr(vision, "resample_conflict", None)
                if callable(resample):
                    resample()
        elif vision_bound:
            publish_current_expected(vision, session_id, session, capture_vision_source(vision, session_id, session))
            resample = getattr(vision, "resample_conflict", None)
            if callable(resample):
                resample()

    if is_platform_or_engine:
        effective_uid = current_user.id if current_user is not None else user_id
        try:
            await _call_gateway_play(
                gateway,
                session_id,
                col,
                gtp_row,
                effective_uid,
                expected_node_id=effective_node_id,
                expected_color=move_player,
            )
            state = session.katrain.get_state()
            session.last_state = state
            tracker = getattr(app.state, "engine_recovery", None)
            if tracker is not None:
                tracker.on_success()
            _flush_expected_and_conflict()
            return {"ok": True, "session_id": session_id, "state": state, "source": source}
        except PlatformMoveRejectedError as e:
            if e.reason != "game_ended":
                raise HTTPException(status_code=409, detail=str(e))
            state = session.katrain.get_state()
            session.last_state = state
            await _record_platform_engine_game_off_request(session, app)
            _flush_expected_and_conflict(game_ended=True)
            return {"ok": True, "session_id": session_id, "state": state, "source": source}

    session_lock = getattr(session, "lock", None)
    lock = session_lock if session_lock is not None else nullcontext()
    with lock:
        if is_ranked:
            guard_ai_ladder_ranked_human_action(session, current_user, "review-confirm")
        with getattr(session.katrain, "ai_ladder_commit_lock", nullcontext()):
            live_node_id, live_turn = _read_live_node_and_turn(session)
            if effective_node_id is not None and (live_node_id is None or live_node_id != effective_node_id):
                raise HTTPException(status_code=409, detail="Game position changed; confirmation is stale")
            if live_turn in ("B", "W") and live_turn != move_player:
                raise HTTPException(status_code=409, detail=f"Out of turn (expects {live_turn})")
            pre_node = getattr(getattr(session.katrain, "game", None), "current_node", None)
            before = _terminal_of(session)
            try:
                session.katrain(
                    "play",
                    (col, gtp_row),
                    guard=getattr(session, "mode", "play") != "research",
                    expected_player=move_player,
                )
            except EndgameConflict as exc:
                raise HTTPException(status_code=409, detail=ENDGAME_CONFLICT_DETAIL.get(exc.reason, str(exc))) from exc
            post_node = getattr(getattr(session.katrain, "game", None), "current_node", None)
            if pre_node is not None and post_node is pre_node:
                raise HTTPException(status_code=409, detail="Move was not applied")
            end = _new_terminal(session, before)
            state = session.katrain.get_state()
            session.last_state = state

    finish_ended = globals().get("_FINISH_ENDED_GAME_FN")
    if end is not None and finish_ended is not None and not state.get("awaiting_count"):
        await finish_ended(session, app, current_user, end)
        state = session.katrain.get_state()
        session.last_state = state

    _flush_expected_and_conflict()
    return {"ok": True, "session_id": session_id, "state": state, "source": source}


async def _handle_confirmed_move(app: FastAPI, vision, session_id: str, move_data, log) -> float:
    """Own this confirmation only for the lifetime of its actual submission call."""
    from katrain.vision.service import VisionService
    from katrain.web.core.physical_play_orchestrator import (
        capture_vision_source,
        publish_current_expected,
        vision_source_is_current,
    )

    try:
        session = app.state.session_manager.get_session(session_id)
    except KeyError:
        session = None
    source = capture_vision_source(vision, session_id, session) if session is not None else None
    bridge = getattr(app.state, "pvp_box_bridge", None)
    remote = None
    if bridge is not None and session is not None and getattr(session, "game_type", None) == "pvp_lobby":
        generation = app.state.box_sso.active_generation
        remote = (generation, bridge.rooms.for_local(generation, session_id))

    def current():
        if remote is not None and (
            app.state.box_sso.active_generation != remote[0]
            or bridge.rooms.for_local(remote[0], session_id) is not remote[1]
        ):
            return False
        if session is None:
            return not isinstance(vision, VisionService) or (
                vision.bound_session_id == session_id
                and (not move_data.binding_epoch or move_data.binding_epoch == vision.binding_epoch)
            )
        try:
            if app.state.session_manager.get_session(session_id) is not session:
                return False
        except KeyError:
            return False
        return vision_source_is_current(vision, source)

    try:
        if not current():
            return 0.0
        if (
            isinstance(vision, VisionService)
            and move_data.binding_epoch
            and (
                move_data.binding_epoch != vision.binding_epoch
                or move_data.expected_revision != vision.expected_revision
            )
        ):
            return 0.0
        return await _submit_confirmed_move(
            app, vision, session_id, move_data, log, source=source, source_current=current
        )
    finally:
        # Flush only real changed authority, before the token-only release in the FIFO.
        # No change means no rearm; an uncertain platform send keeps its own pending ctx.
        try:
            if session is not None and current() and isinstance(vision, VisionService):
                orchestrator = getattr(app.state, "physical_play", None)
                if orchestrator is not None and hasattr(orchestrator, "binding_source"):
                    orchestrator.on_game_state(None, source=source)
                else:
                    publish_current_expected(vision, session_id, session, source)
        finally:
            if isinstance(vision, VisionService):
                vision.release_confirmed_move(move_data)


async def _submit_confirmed_move(
    app: FastAPI, vision, session_id: str, move_data, log, *, source=None, source_current=None
) -> float:
    """Handle one vision ConfirmedMove for the bound session. Extracted from
    _vision_move_poller (which is otherwise a bare infinite loop) so tests can
    drive this per-move logic directly with a mocked gateway/vision, per Task 7's
    testability note.

    Returns the extra retry-throttle delay the poller should sleep before its next
    poll: 0.0 normally (the loop's own 0.02s tick is enough), 0.5 on an out-of-turn
    ignore or a re-armed gateway failure (unchanged pre-Task-7 throttle — a rejected
    move produces no game_update, so nothing else naturally slows the retry loop).
    """
    from katrain.vision.katrain_bridge import vision_move_to_katrain
    from katrain.web.platforms.gateway import PlatformMoveRejectedError, is_platform_engine_session

    from katrain.web.core.physical_play_orchestrator import publish_current_expected, vision_source_is_current

    def current():
        return source_current() if source_current is not None else vision_source_is_current(vision, source)

    manager = app.state.session_manager
    tracker = getattr(app.state, "engine_recovery", None)
    try:
        session = manager.get_session(session_id)
    except KeyError:
        session = None
    if not session:
        # Task 7 table: "session missing" clears the episode and continues — the
        # game this episode belonged to is gone, so there is nothing left to retry.
        if tracker is not None:
            tracker.clear()
        return 0.0

    if getattr(session.katrain, "game_type", None) == "pvp_local":
        # Local confirmations are accepted only through a token-bound full-board window.
        # A stale ordinary free-play event must never enter the local game.
        return 0.0

    def _rearm_detection() -> None:
        if not current():
            return
        orchestrator = getattr(app.state, "physical_play", None)
        orch_source = getattr(orchestrator, "binding_source", None) if orchestrator is not None else None
        orch_session_id = (
            getattr(orch_source, "session_id", getattr(orchestrator, "_session_id", session_id))
            if orch_source is not None
            else None
        )
        if orch_source is not None and orch_session_id == session_id:
            orchestrator.on_game_state(None, source=source, force_rearm=True)
        else:
            publish_current_expected(vision, session_id, session, source, force_rearm=True)

    # Re-arming after a TERMINAL refusal re-pushes the same frozen board, so the same
    # leftover stone re-confirms and is refused again every consistency window, forever.
    # Measured on RK3562 2026-09-20: 732 refusals over 26 minutes after one game ended.
    # A non-terminal refusal (wrong turn, stale position) is transient and must still
    # re-arm — the position really will change.
    TERMINAL_REASONS = frozenset({"already_ended", "remote_ended"})

    def _rearm_unless_terminal(exc: BaseException) -> None:
        if isinstance(exc, EndgameConflict) and exc.reason in TERMINAL_REASONS:
            return
        _rearm_detection()

    # L0a + shared physical/node/parent-board guard.
    move_player = "B" if move_data.color == 1 else "W"
    gateway = getattr(app.state, "platform_gateway", None)
    is_pvp_lobby = getattr(session, "game_type", None) == "pvp_lobby"
    is_ranked = is_ai_ladder_ranked_session(session)
    is_platform_or_engine = bool(
        gateway and (gateway.is_platform_game(session_id) or is_platform_engine_session(session))
    )
    fail_closed = is_ranked or is_pvp_lobby or is_platform_or_engine
    move_expected_node_id = getattr(move_data, "expected_node_id", None)
    move_seq = int(getattr(move_data, "observation_seq", 0))
    move_binding_epoch = getattr(move_data, "binding_epoch", 0) or None
    move_expected_revision = getattr(move_data, "expected_revision", None) if move_binding_epoch else None

    validation = _validate_physical_submission(
        app,
        vision,
        session_id,
        session,
        move_data.row,
        move_data.col,
        move_data.color,
        expected_node_id=move_expected_node_id,
        expected_color=move_player,
        fail_closed=fail_closed,
        binding_epoch=move_binding_epoch,
        expected_revision=move_expected_revision,
        move_seq=move_seq,
        require_observed=False,
        source_current=current,
        log=log,
    )
    if not validation.ok:
        if validation.reason in ("source_stale", "vision_unbound", "stale_binding", "stale_revision"):
            return 0.0
        log.info(
            "Vision move rejected by physical guard (%s): col=%d row=%d color=%s — %s",
            validation.reason,
            move_data.col,
            move_data.row,
            move_player,
            validation.detail,
        )
        if validation.reason != "board_not_caught_up":
            _rearm_detection()
        return 0.5

    if is_ranked:
        try:
            with session.lock:
                if not current():
                    return 0.0
                if getattr(vision, "bound_session_id", None) != session_id:
                    raise HTTPException(status_code=403, detail="vision is no longer bound to this session")
                binding = getattr(app.state, "ranked_vision_binding", None)
                snapshot = guard_ranked_vision_binding(session, binding, "physical-play")
                if move_player != snapshot.user_color:
                    raise HTTPException(status_code=403, detail="physical move color does not match the human seat")
                guard_ai_ladder_ranked_human_action(session, SimpleNamespace(id=binding.user_id), "physical-play")
                move = vision_move_to_katrain(move_data.col, move_data.row, move_data.color, board_size=19)
                # r1:守卫在对局提交锁里再判一次(已终局 / 远端已结束 / 不是这颗子的颜色)。
                session.katrain("play", move.coords, guard=True, expected_player=move_player)
        except (HTTPException, ValueError, EndgameConflict) as exc:
            log.info("Ranked vision move rejected for session %s: %s", session_id, exc)
            _rearm_unless_terminal(exc)
            return 0.5

        log.info("Ranked vision move submitted: col=%d row=%d color=%d", move_data.col, move_data.row, move_data.color)
        orchestrator = getattr(app.state, "physical_play", None)
        if orchestrator is None:
            _rearm_detection()
        return 0.0

    # Local authority can be ahead of its last broadcast (e.g. W16 committed
    # while last_state still shows B15). Verify under session.lock -> ai_ladder_commit_lock.
    expected_player = (session.last_state or {}).get("player_to_move")
    if not is_pvp_lobby and not is_platform_or_engine:
        session_lock = getattr(session, "lock", None)
        lock = session_lock if session_lock is not None else nullcontext()
        with lock:
            with getattr(session.katrain, "ai_ladder_commit_lock", nullcontext()):
                if not current():
                    return 0.0
                expected_player = session.katrain.next_player_to_move()
    if expected_player and move_player != expected_player:
        log.info("Vision move %s out of turn (expects %s) — ignored", move_player, expected_player)
        _rearm_detection()
        return 0.5

    move = vision_move_to_katrain(move_data.col, move_data.row, move_data.color, board_size=19)
    coords = (move.coords[0], move.coords[1])
    bridge = getattr(app.state, "pvp_box_bridge", None)
    if bridge is not None and is_pvp_lobby:
        from katrain.web.core.pvp_box_bridge import PvpBoxAuthError, PvpBoxRemoteError

        orchestrator = getattr(app.state, "physical_play", None)
        if getattr(orchestrator, "remote_disconnected", False) is True:
            log.info("PvP physical move held while central room is disconnected")
            return 0.5
        generation = app.state.box_sso.active_generation
        room = bridge.rooms.for_local(generation, session_id)
        if room is None or getattr(vision, "bound_session_id", None) != session_id or move_player != room.my_color:
            log.info("PvP physical move refused: room, binding or color changed")
            _rearm_detection()
            return 0.5
        try:
            payload = await bridge.forward_move(generation, session_id, coords=list(coords))
        except httpx.HTTPStatusError as exc:
            if not current():
                return 0.0
            log.info("Central PvP physical move rejected: %s", exc)
            _rearm_detection()
            return 0.5
        except (PvpBoxAuthError, PvpBoxRemoteError) as exc:
            if not current():
                return 0.0
            log.warning("Central PvP physical move was not accepted: %s", exc)
            manager.broadcast_to_session(session_id, {"type": "pvp_central_disconnected"})
            orchestrator = getattr(app.state, "physical_play", None)
            if orchestrator is not None:
                orchestrator.enter_remote_disconnected()
            _rearm_detection()
            return 0.5
        if not current():
            return 0.0
        state = bridge.newer_state(session.last_state, payload["state"])
        if state is not session.last_state:
            session.last_state = state
            manager.broadcast_to_session(session_id, {"type": "game_update", "state": state})
            orchestrator = getattr(app.state, "physical_play", None)
            if orchestrator is not None:
                orchestrator.on_game_state(state, source=source)
        return 0.0

    if is_platform_or_engine:
        game_id = gateway.get_game_id(session_id) or ""
        effective_expected_node_id = move_expected_node_id if move_expected_node_id is not None else validation.node_id
        try:
            await _call_gateway_play(
                gateway,
                session_id,
                coords[0],
                coords[1],
                user_id=0,
                expected_node_id=effective_expected_node_id,
                expected_color=move_player,
            )
        except PlatformMoveRejectedError as e:
            if not current():
                return 0.0
            log.warning("Platform gateway rejected vision move: %s", e)
            rearm = _apply_engine_recovery_outcome(app, manager, session_id, game_id, coords, e.reason, str(e))
            if e.reason == "game_ended":
                await _record_platform_engine_game_off_request(session, app)
                if not current():
                    return 0.0
            if rearm:
                if e.reason not in ("pending", "uncertain_submission", "needs_resync"):
                    _rearm_detection()
                return 0.5
            return 0.0
        except Exception as gw_err:
            if not current():
                return 0.0
            log.warning("Platform gateway rejected vision move: %s", gw_err)
            rearm = _apply_engine_recovery_outcome(
                app, manager, session_id, game_id, coords, "engine_error", str(gw_err)
            )
            if rearm:
                _rearm_detection()
                return 0.5
            return 0.0
        else:
            if not current():
                return 0.0
            if tracker is not None:
                tracker.on_success()
    else:
        # 上面的本地预检查读取实时轮次;这里仍在对局提交锁内把最终判别与落子原子完成
        # (已终局 / 轮到 AI / 不是这颗子的颜色)。被拒时照「不轮到」那一支重新布防、节流 0.5 秒。
        # 与跨平台 N13 在同一函数相邻改动,合并时逐段对。
        try:
            with session.lock:
                if not current():
                    return 0.0
                from katrain.vision.service import VisionService
                from katrain.web.api.v1.endpoints.vision import reference_candidate_enabled_for_session

                collector = None
                if (
                    isinstance(vision, VisionService)
                    and source is not None
                    and reference_candidate_enabled_for_session(app, session_id, session)
                ):
                    with session.katrain.ai_ladder_commit_lock:
                        if not current():
                            return 0.0
                        baseline = vision.capture_reference_baseline(source, move_data)

                    def collector(game, parent, node, accepted_board):
                        # _do_play owns the real game commit lock here. Never read a
                        # later `current_node` to claim this camera candidate.
                        if (
                            baseline is not None
                            and current()
                            and session.katrain.game is game
                            and source.game_identity == ("local", game)
                            and baseline.expected_node_id == id(parent)
                        ):
                            vision.publish_accepted_reference(
                                source, move_data, baseline, id(node), id(parent), accepted_board
                            )

                kwargs = {"_reference_committed": collector} if collector is not None else {}
                session.katrain("play", move.coords, guard=True, expected_player=move_player, **kwargs)
        except EndgameConflict as exc:
            log.info("Vision move %s refused for session %s: %s", move_player, session_id, exc.reason)
            _rearm_unless_terminal(exc)
            return 0.5

    log.info(
        "Vision move submitted: col=%d row=%d color=%d",
        move_data.col,
        move_data.row,
        move_data.color,
    )
    orchestrator = getattr(app.state, "physical_play", None)
    if orchestrator is None:
        _rearm_detection()
    return 0.0


async def _vision_move_poller(app: FastAPI):
    """Poll vision worker for confirmed moves and inject them into the bound session.

    Q4 blocking happens WORKER-SIDE: while the physical board owes a placement or
    removal, the orchestrator pauses move detection, so no ConfirmedMove is produced
    at all. Holding confirmed moves here was rejected — MoveDetector advances its
    baseline at confirm time, so held moves can go stale and corrupt the game.
    Expected-board pushes now happen in the orchestrator's update_state_callback
    wrapper (single authority); a fallback remains for vision-without-orchestrator.

    Per-move handling lives in _handle_confirmed_move (Task 7 extraction) — this
    loop is now just the poll/dispatch/throttle shell.
    """
    from katrain.vision.ipc import ConfirmedMove

    log = logging.getLogger("katrain_web.vision")
    while True:
        try:
            vision = getattr(app.state, "vision", None)
            if vision and vision.bound_session_id:
                gate = getattr(app.state, "hardware_recovery_gate", None)
                use = gate.try_use() if gate is not None else nullcontext()
                if use is not None:
                    with use:
                        move_data = vision.get_confirmed_move()
                        retry_delay = 0
                        if move_data and isinstance(move_data, ConfirmedMove):
                            retry_delay = await _handle_confirmed_move(
                                app, vision, vision.bound_session_id, move_data, log
                            )
                    if retry_delay:
                        await asyncio.sleep(retry_delay)
                        continue
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.error("Vision move poller error: %s", e)
        await asyncio.sleep(0.02)


def build_frontend(force: bool = False):
    ui_path = Path(__file__).resolve().parent / "ui"
    if not (ui_path / "package.json").exists():
        logging.getLogger("katrain_web").warning("Frontend source not found, skipping build.")
        return

    import shutil
    import subprocess
    import sys

    # Board/kiosk terminals serve the lean kiosk-2d bundle (no three.js, board-proxy
    # API base); the full server serves the complete build. Build/check the matching
    # output so board mode never falls back to the full bundle (which calls
    # /api/v1/live and 503s in board mode).
    is_board = settings.KATRAIN_MODE == "board"
    build_cmd = ["npm", "run", "build:kiosk-2d"] if is_board else ["npm", "run", "build"]
    out_dirname = "static-kiosk-2d" if is_board else "static"
    static_index = ui_path.parent / out_dirname / "index.html"
    if static_index.exists() and not force:
        logging.getLogger("katrain_web").info(
            "Frontend already built at %s, skipping (use --force-build to rebuild).",
            static_index.parent,
        )
        return

    if not shutil.which("npm"):
        logging.getLogger("katrain_web").warning("npm not found, skipping frontend build. UI might be outdated.")
        return

    print(f"Building frontend ({out_dirname})...", flush=True)
    try:
        # Check dependencies
        if not (ui_path / "node_modules").exists():
            print("Installing frontend dependencies...", flush=True)
            subprocess.run(["npm", "install"], cwd=ui_path, check=True, capture_output=False)

        # Build
        subprocess.run(build_cmd, cwd=ui_path, check=True, capture_output=False)
        print("Frontend build successful.", flush=True)
    except subprocess.CalledProcessError as e:
        print(f"Frontend build failed with exit code {e.returncode}.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Unexpected error during frontend build: {e}", file=sys.stderr)
        sys.exit(1)


def _coerce_vision_auto_exposure(value: str | None, log) -> str | None:
    if value == "software":
        log.warning(
            "--vision-auto-exposure=software is deprecated and has been replaced by hardware AE; using hardware"
        )
        return "hardware"
    return value


def build_parser() -> argparse.ArgumentParser:
    default_host = settings.KATRAIN_HOST
    default_port = settings.KATRAIN_PORT
    parser = argparse.ArgumentParser(description="Run KaTrain Web UI server")
    parser.add_argument(
        "--host",
        default=default_host,
        help="Host to bind the server to. Default: $KATRAIN_HOST or 0.0.0.0.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help="Port to bind the server to. Default: $KATRAIN_PORT or 8001.",
    )
    parser.add_argument("--reload", action="store_true")
    parser.add_argument(
        "--force-build",
        action="store_true",
        help="Force a fresh `npm run build` even if katrain/web/static/index.html already exists.",
    )
    parser.add_argument("--log-level", default="warning")
    parser.add_argument("--disable-engine", action="store_true")
    parser.add_argument(
        "--ui",
        default=None,
        help="Interface mode to use. web (default) starts the FastAPI server, while desktop launches the Kivy GUI.",
    )
    parser.add_argument(
        "--vision-backend", default="onnx", choices=["onnx", "rknn", "ultralytics"], help="Vision inference backend"
    )
    parser.add_argument(
        "--vision-model", default=None, help="Path to vision model file. Providing this enables the vision service."
    )
    parser.add_argument("--vision-camera", default="0", help="Camera device ID (int) or path (e.g. /dev/video73)")
    parser.add_argument(
        "--vision-resolution", default="1280x720", help="Camera resolution WxH (e.g. 640x480, 1280x720, 2560x1440)"
    )
    parser.add_argument(
        "--vision-confidence",
        type=float,
        default=None,
        help="Detection confidence threshold (default: 0.5). Lower to catch weak real stones; "
        "raise to reject glare false positives.",
    )
    parser.add_argument(
        "--vision-confidence-keep",
        type=float,
        default=None,
        help="Hysteresis 'keep' threshold: a cell already holding a stone keeps it at this lower "
        "confidence (default: max(0.25, confidence - 0.15)). Fights weak-light flicker.",
    )
    parser.add_argument(
        "--vision-parallax",
        choices=["auto", "off"],
        default="auto",
        help="Stone-parallax correction: 'auto' derives it from the geometry lock (a calibrate_parallax "
        "file under --hardware-vision-dir wins when present); 'off' disables it.",
    )
    parser.add_argument(
        "--vision-confidence-sustain",
        type=float,
        default=None,
        help="Sustain tier below 'keep': detections down to this confidence can only keep an existing "
        "stone alive, never add one or reach any other consumer (default: min(0.20, keep)).",
    )
    parser.add_argument(
        "--vision-enhance",
        choices=["clahe", "off"],
        default=None,
        help="Pre-inference enhancement of the warped board image (default: clahe — "
        "measurably lifts weak-light stone confidence).",
    )
    parser.add_argument(
        "--vision-move-frames",
        type=int,
        default=None,
        help="Consecutive stable frames a single new stone must persist before it is accepted "
        "as a move (default: 5). Raise to reject transient false positives; lower for snappier "
        "move registration.",
    )
    parser.add_argument(
        "--vision-move-fast-frames",
        type=int,
        default=None,
        help="Consecutive stable frames for a high-confidence move to fast-confirm "
        "(default: profile-defined, 3 for default / 2 for repvgg_grid19).",
    )
    parser.add_argument(
        "--vision-frame-average",
        type=int,
        default=None,
        help="Rolling average of the last N warped frames before inference (default: 8; 0/1 "
        "disables). Cuts weak-light sensor noise ~sqrt(N); auto-resets on motion.",
    )
    parser.add_argument(
        "--vision-ambiguous-confidence",
        type=float,
        default=None,
        help="Confirmed moves below this confidence go to the on-screen confirmation card "
        "instead of auto-playing (default: 0.55). Far-side stones meter ~0.36-0.45 on the "
        "Mac rig — lower this to auto-play them.",
    )
    parser.add_argument(
        "--vision-reference-check",
        choices=["off", "shadow", "on"],
        default=None,
        help="Per-cell comparison against the last frame whose board matched the game: 'on' keeps the "
        "occupancy of cells that look structurally unchanged (bounded per cell), 'shadow' only logs "
        "what it would do (default), 'off' disables it.",
    )
    parser.add_argument(
        "--vision-auto-exposure",
        choices=["hardware", "off", "software"],
        default=None,
        help="Runtime exposure control: hardware (native camera AE, default) or off "
        "(legacy 'software' is deprecated and coerced to 'hardware').",
    )
    parser.add_argument(
        "--vision-ae-target",
        default=None,
        help="Deprecated no-op flag kept for CLI backward compatibility (ignored).",
    )
    parser.add_argument(
        "--led-serial-port",
        default=None,
        help="Serial port of the ESP32-S3 LED board (e.g. /dev/cu.usbmodem2101). Providing this enables the LED service.",
    )
    parser.add_argument("--led-baud-rate", type=int, default=115200, help="LED serial baud rate. Default: 115200.")
    parser.add_argument(
        "--led-lut-path", default=None, help="Optional JSON (row,col)->index LUT; defaults to the built-in formula."
    )
    parser.add_argument(
        "--hint-engine",
        choices=["local", "cloud", "off"],
        default=None,
        help="AI hint engine routing for physical play (default: cloud, needs CLOUD_KATAGO_URL; falls back to local)",
    )
    parser.add_argument("--hint-top-n", type=int, default=None, help="AI hint top-N points (default: 3)")
    parser.add_argument(
        "--capture-camera",
        default=None,
        help="Camera device for physical-board capture/calibration (int or /dev/videoN). Shared with VisionService.",
    )
    parser.add_argument(
        "--capture-dir", default="~/.katrain/baipu_captures", help="Output dir for captured frames + manifests."
    )
    parser.add_argument("--capture-resolution", default="1280x720", help="Capture camera resolution WxH.")
    parser.add_argument(
        "--capture-exposure",
        type=float,
        default=None,
        help="Manual exposure value (camera-specific; tuned on the box).",
    )
    parser.add_argument(
        "--hardware-vision-dir",
        default=None,
        help="eMMC directory containing atomic geometry and camera-control generations.",
    )
    parser.add_argument(
        "--baipu-fiducial-mode",
        default=None,
        choices=["auto", "every-move", "off"],
        help="Geometry mode during baipu capture: auto (no-LED, default, live play) | "
        "every-move (LED fiducial, sub-pixel — use for TRAINING data capture) | off. "
        "Also settable via $KATRAIN_BAIPU_FIDUCIAL_MODE.",
    )
    parser.add_argument(
        "--baipu-collect",
        action="store_true",
        help="摆谱时逐手拍照采 YOLO 训练帧(需同时给 --capture-camera)。默认关:上线版摆谱不拍照。"
        " Also settable via $KATRAIN_BAIPU_COLLECT=1.",
    )
    return parser


def run_web():
    log = logging.getLogger("katrain_web")
    parser = build_parser()
    args, _unknown = parser.parse_known_args()
    settings._hardware_vision_dir = args.hardware_vision_dir
    if args.baipu_fiducial_mode:
        settings._baipu_fiducial_mode = args.baipu_fiducial_mode
    if args.baipu_collect:
        settings._baipu_collect = True

    # Configure vision service if model path provided
    if args.vision_model:
        from katrain.vision.config_service import VisionServiceConfig

        camera_dev = int(args.vision_camera) if args.vision_camera.isdigit() else args.vision_camera
        res_w, res_h = (int(x) for x in args.vision_resolution.split("x"))
        vision_kwargs = dict(
            enabled=True,
            backend=args.vision_backend,
            model_path=args.vision_model,
            camera_device=camera_dev,
            camera_width=res_w,
            camera_height=res_h,
            process_mode="worker" if settings.KATRAIN_MODE == "board" else "inprocess",
        )
        if args.vision_confidence is not None:
            vision_kwargs["confidence_threshold"] = args.vision_confidence
        if args.vision_confidence_keep is not None:
            vision_kwargs["confidence_keep"] = args.vision_confidence_keep
        if args.vision_confidence_sustain is not None:
            vision_kwargs["confidence_sustain"] = args.vision_confidence_sustain
        vision_kwargs["parallax_enabled"] = args.vision_parallax == "auto"
        if args.vision_enhance is not None:
            vision_kwargs["enhance"] = args.vision_enhance
        if args.vision_move_frames is not None:
            vision_kwargs["move_confirm_frames"] = args.vision_move_frames
        if args.vision_move_fast_frames is not None:
            vision_kwargs["move_confirm_fast_frames"] = args.vision_move_fast_frames
        if args.vision_frame_average is not None:
            vision_kwargs["frame_average"] = args.vision_frame_average
        if args.vision_ambiguous_confidence is not None:
            vision_kwargs["ambiguous_confidence"] = args.vision_ambiguous_confidence
        coerced_ae = _coerce_vision_auto_exposure(args.vision_auto_exposure, log)
        if coerced_ae is not None:
            vision_kwargs["auto_exposure"] = coerced_ae
        if args.vision_reference_check is not None:
            vision_kwargs["reference_check"] = args.vision_reference_check
        settings._vision_config = VisionServiceConfig(**vision_kwargs)

    # Configure LED service if a serial port was provided
    if args.led_serial_port:
        from katrain.web.core.led_service import LedServiceConfig

        settings._led_config = LedServiceConfig(
            enabled=True,
            serial_port=args.led_serial_port,
            baud_rate=args.led_baud_rate,
            lut_path=args.led_lut_path,
        )

    # Configure physical-play orchestrator overrides if provided
    if args.hint_engine is not None or args.hint_top_n is not None:
        from katrain.web.core.physical_play import PhysicalPlayConfig

        settings._physical_play_config = PhysicalPlayConfig(
            hint_engine=args.hint_engine or PhysicalPlayConfig.hint_engine,
            hint_top_n=args.hint_top_n or 3,
        )

    # Configure capture service if a capture camera was provided
    if args.capture_camera is not None:
        from katrain.web.core.capture_service import CaptureServiceConfig

        cap_dev = int(args.capture_camera) if str(args.capture_camera).isdigit() else args.capture_camera
        cap_w, cap_h = (int(x) for x in args.capture_resolution.split("x"))
        settings._capture_config = CaptureServiceConfig(
            enabled=True,
            camera_device=cap_dev,
            width=cap_w,
            height=cap_h,
            out_dir=args.capture_dir,
            exposure=args.capture_exposure,
        )

    # Build frontend if running in web mode and not explicitly disabled (could add flag later if needed)
    # We only build if we are actually starting the web server, or if --ui=web is explicit
    # However, create_app is used by uvicorn workers too, so we should be careful.
    # But run_web is the entry point.
    if not args.reload:  # Skip build in reload mode to avoid loops
        build_frontend(force=args.force_build)

    import uvicorn

    host = args.host
    port = args.port

    # Configure uvicorn logging to reduce noise
    log_config = uvicorn.config.LOGGING_CONFIG
    log_config["formatters"]["default"]["fmt"] = "%(levelname)s:     %(message)s"
    log_config["formatters"]["access"]["fmt"] = "%(levelname)s:     %(message)s"

    print(f"\n" + "=" * 50, flush=True)
    print(f"Starting KaTrain Web UI", flush=True)
    if host == "0.0.0.0":
        print(f"Local access: http://127.0.0.1:{port}", flush=True)
        print(f"Network access: http://<your-ip-address>:{port}", flush=True)
    else:
        print(f"Access: http://{host}:{port}", flush=True)
    print("=" * 50 + "\n", flush=True)

    app = create_app(enable_engine=not args.disable_engine)
    uvicorn.run(
        app,
        host=host,
        port=port,
        reload=args.reload,
        log_level=args.log_level,
        access_log=False,  # Disable access logs to keep console clean for KataGo logs
    )


if __name__ == "__main__":
    run_web()
