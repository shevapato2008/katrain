"""Vision REST API endpoints — thin proxies to VisionService."""

from __future__ import annotations

import asyncio
import logging
import httpx

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, field_validator
from katrain.web.api.v1.endpoints.auth import get_current_user_optional
from katrain.web.core.ranked_session_guard import (
    RankedVisionBinding,
    guard_ai_ladder_ranked_owner,
    guard_ranked_vision_binding,
    is_ai_ladder_ranked_session,
)
from katrain.web.models import User, VisionReviewConfirmRequest, VisionReviewResampleRequest
from katrain.vision.service import VisionService, binding_game_identity
from katrain.web.core.physical_play_orchestrator import capture_vision_source, publish_current_expected

logger = logging.getLogger(__name__)
router = APIRouter()


# -- Request models ----------------------------------------------------------


class BindRequest(BaseModel):
    session_id: str


class SetupModeRequest(BaseModel):
    target_board: list[list[int]]  # (board_size x board_size) matrix
    setup_id: str | None = None


class DenyStoneRequest(BaseModel):
    row: int
    col: int


class ResetSyncRequest(BaseModel):
    # "digital" = trust-digital recovery (kiosk 重置识别 / escalation restored): re-baseline
    # to the game, clear the stuck removal/pause. "physical" = accept the camera board as-is
    # (ambiguous-stone 忽略): keep the ignored stone in the detector baseline so it doesn't
    # re-fire.
    adopt: str = "digital"
    session_id: str | None = None
    game_id: str | None = None


# -- Helpers -----------------------------------------------------------------


def reference_candidate_enabled_for_session(app, session_id: str, session) -> bool:
    """Only the ordinary local free route publishes accepted-reference receipts."""
    from katrain.web.platforms.gateway import is_platform_engine_session

    if (
        is_ai_ladder_ranked_session(session)
        or getattr(session, "game_type", "free") != "free"
        or getattr(session.katrain, "game_type", "free") != "free"
        or is_platform_engine_session(session)
    ):
        return False
    gateway = getattr(app.state, "platform_gateway", None)
    return not (gateway and gateway.is_platform_game(session_id))


def _get_vision(request: Request):
    """Get VisionService from app state, raise 404 if not enabled."""
    vision = getattr(request.app.state, "vision", None)
    if vision is None:
        raise HTTPException(status_code=404, detail="Vision service not enabled")
    return vision


def _drain_stale_move_queue(request: Request) -> None:
    """Review M1: app.state.vision_move_queue is the queue route_vision_event feeds
    ConfirmedMove events into; drain it on every bind/unbind so a move queued for
    the OLD session (or before any session was ever bound) can't cross into
    whatever session (re)binds next. VisionService.bind_session/unbind_session
    separately clear the service-side pending-moves deque -- this covers the
    app-level queue, which may not exist at all in tests / vision-disabled apps."""
    queue = getattr(request.app.state, "vision_move_queue", None)
    if queue is None:
        return
    while not queue.empty():
        try:
            queue.get_nowait()
        except Exception:
            break


def _consume_recovery_episode(request: Request, body: "EngineMoveRecoveryRequest", current_user=None):
    """Task 8 (B4/M5/D8) shared guard for both engine-move/retry and .../cancel:
    validate that an active recovery episode exists for `body.session_id`, that
    vision is currently bound to that same session, and that `body.recovery_token`
    matches -- THEN atomically detach it (CAS via tracker.consume()) so a concurrent
    second call (double-click, or a retry racing a cancel) can never also succeed.

    Auth level matches M5: bound-session+token is the primary check (no separate
    user/session-cookie auth here, consistent with the rest of this file's vision
    endpoints -- they're all trusted-kiosk-LAN, session_id-scoped)."""
    vision = _get_vision(request)
    manager = getattr(request.app.state, "session_manager", None)
    if manager is not None:
        try:
            session = manager.get_session(body.session_id)
        except KeyError:
            session = None
        if session is not None and is_ai_ladder_ranked_session(session):
            guard_ai_ladder_ranked_owner(session, current_user, "engine-move-recovery")
            guard_ranked_vision_binding(
                session, getattr(request.app.state, "ranked_vision_binding", None), "engine-move-recovery"
            )
    tracker = getattr(request.app.state, "engine_recovery", None)
    if tracker is None or vision.bound_session_id != body.session_id:
        raise HTTPException(status_code=409, detail="No active engine-move recovery for this session")
    episode = tracker.consume(body.recovery_token)
    if episode is None:
        raise HTTPException(status_code=409, detail="Recovery token is stale or already consumed")
    return episode


# -- Endpoints ---------------------------------------------------------------


@router.get("/status")
async def vision_status(request: Request):
    """Return vision service status."""
    vision = getattr(request.app.state, "vision", None)
    led = getattr(request.app.state, "led", None)
    led_connected = led.is_board_connected() if led is not None else None
    reference = {
        "reference_status": "unavailable",
        "reference_reason": None,
        "reference_target_node_id": None,
        "reference_target_revision": None,
        "reference_source_node_id": None,
        "reference_source_revision": None,
    }
    if vision is None:
        return {
            **reference,
            "enabled": False,
            "camera_connected": False,
            "pose_locked": False,
            "sync_state": "idle",
            "bound_session_id": None,
            "camera_ready": False,
            "geometry_ready": False,
            "model_ready": False,
            "recognition_ready": False,
            "led_connected": led_connected,
        }

    vision.refresh_status()
    reference = {key: getattr(vision._latest_status, key, default) for key, default in reference.items()}
    return {
        **reference,
        "enabled": vision.enabled,
        "camera_connected": vision.camera_status == "connected",
        "pose_locked": vision.pose_lock_status == "locked",
        "sync_state": vision.sync_state,
        "bound_session_id": vision.bound_session_id,
        "camera_ready": vision._latest_status.camera_ready,
        "geometry_ready": vision._latest_status.geometry_ready,
        "model_ready": vision._latest_status.model_ready,
        "recognition_ready": vision._latest_status.recognition_ready,
        "led_connected": led_connected,
    }


@router.get("/stream")
async def vision_stream(request: Request):
    """MJPEG video stream of the camera preview (2-3 fps, backpressure-aware)."""
    vision = _get_vision(request)
    vision.set_viewer_active(True)

    async def generate():
        try:
            while True:
                jpeg = vision.get_preview_jpeg()
                if jpeg:
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: " + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n"
                    )
                await asyncio.sleep(0.05)  # ~20 fps polling
        finally:
            vision.set_viewer_active(False)

    return StreamingResponse(generate(), media_type="multipart/x-mixed-replace;boundary=frame")


@router.get("/detected-board")
async def get_detected_board(request: Request):
    """Return the latest detected board state and camera frame identity metadata."""
    vision = _get_vision(request)
    details_fn = getattr(vision, "get_board_observation_details", None)
    if callable(details_fn):
        details = details_fn()
        if isinstance(details, dict):
            return {
                "board": details.get("board"),
                "observation_seq": int(details.get("observation_seq", 0) or 0),
                "camera_stream_generation": int(details.get("camera_stream_generation", 0) or 0),
                "camera_frame_seq": int(details.get("camera_frame_seq", 0) or 0),
                "camera_frame_ts": float(details.get("camera_frame_ts", 0.0) or 0.0),
                "frame_usable": bool(details.get("frame_usable", False)),
            }
    if callable(getattr(vision, "refresh_status", None)):
        vision.refresh_status()
    board = vision.get_detected_board()
    status = getattr(vision, "_latest_status", None)
    return {
        "board": board,
        "observation_seq": int(getattr(status, "observation_seq", 0) or 0),
        "camera_stream_generation": int(getattr(status, "camera_stream_generation", 0) or 0),
        "camera_frame_seq": int(getattr(status, "camera_frame_seq", 0) or 0),
        "camera_frame_ts": float(getattr(status, "camera_frame_ts", 0.0) or 0.0),
        "frame_usable": bool(getattr(status, "frame_usable", False)),
    }


@router.post("/pose-lock/confirm")
async def confirm_pose_lock(request: Request):
    """Confirm board pose lock after calibration."""
    vision = _get_vision(request)
    ok = vision.confirm_pose_lock()
    return {"ok": ok}


@router.post("/bind")
async def bind_session(
    request: Request, body: BindRequest, current_user: User | None = Depends(get_current_user_optional)
):
    """Bind vision to a game session."""
    vision = _get_vision(request)
    manager = request.app.state.session_manager
    request.app.state.vision_bind_generation = getattr(request.app.state, "vision_bind_generation", 0) + 1
    bind_generation = request.app.state.vision_bind_generation
    binding_epoch = getattr(vision, "binding_epoch", 0)
    try:
        session = manager.get_session(body.session_id)
    except KeyError:
        # A stale tab re-binding a session lost to a server restart must get a clean
        # 404, not a KeyError 500 (SessionManager.get_session raises, not returns None).
        session = None
    if session is None:
        raise HTTPException(status_code=404, detail=f"Session {body.session_id} not found")
    bridge = getattr(request.app.state, "pvp_box_bridge", None)
    if bridge is not None and getattr(session, "game_type", None) == "pvp_lobby":
        from katrain.web.core.pvp_box_bridge import PvpBoxAuthError, PvpBoxRemoteError

        generation = request.app.state.box_sso.active_generation
        game_identity = binding_game_identity(session)
        room = bridge.rooms.for_local(generation, body.session_id)
        if current_user is None or room is None or room.local_user_id != current_user.id:
            raise HTTPException(status_code=403, detail="PvP room unavailable")

        def request_is_current():
            return (
                request.app.state.vision_bind_generation == bind_generation
                and getattr(vision, "binding_epoch", 0) == binding_epoch
                and request.app.state.box_sso.active_generation == generation
                and bridge.rooms.for_local(generation, body.session_id) is room
                and manager.get_session(body.session_id) is session
                and binding_game_identity(session) == game_identity
            )

        try:
            payload = await bridge.fetch_state(generation, body.session_id)
        except PvpBoxAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except PvpBoxRemoteError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404 and request_is_current():
                bridge.rooms.discard_local(body.session_id)
                manager.remove_session(body.session_id)
            raise HTTPException(status_code=exc.response.status_code, detail=exc.response.text) from exc
        if not request_is_current():
            raise HTTPException(status_code=409, detail="Vision binding changed during remote fetch")
        state = bridge.newer_state(session.last_state, payload["state"])
        if state.get("board_size") not in ([19, 19], (19, 19), 19):
            raise HTTPException(status_code=409, detail="physical PvP requires a 19x19 board")
        session.last_state = state
        if isinstance(vision, VisionService):
            vision.bind_session(body.session_id, session=session)
        else:
            vision.bind_session(body.session_id)
        request.app.state.ranked_vision_binding = None
        _drain_stale_move_queue(request)
        orchestrator = getattr(request.app.state, "physical_play", None)
        if orchestrator is not None:
            orchestrator.on_bind(body.session_id, session)
        else:
            publish_current_expected(
                vision, body.session_id, session, capture_vision_source(vision, body.session_id, session)
            )
        return {"ok": True, "session_id": body.session_id}
    ranked_binding = None
    if is_ai_ladder_ranked_session(session):
        with session.lock:
            snapshot = guard_ai_ladder_ranked_owner(session, current_user, "bind-vision")
            board_size = session.katrain.get_state().get("board_size")
            if board_size not in ([19, 19], (19, 19), 19):
                raise HTTPException(status_code=409, detail="physical ranked play currently requires a 19x19 board")
            ranked_binding = RankedVisionBinding(
                session_id=session.session_id,
                user_id=snapshot.user_id,
                user_color=snapshot.user_color,
                game_id=snapshot.game_id,
            )

    if isinstance(vision, VisionService):
        vision.bind_session(
            body.session_id,
            session=session,
            reference_candidate_enabled=reference_candidate_enabled_for_session(request.app, body.session_id, session),
        )
    else:
        vision.bind_session(body.session_id)
    request.app.state.ranked_vision_binding = ranked_binding
    _drain_stale_move_queue(request)

    # 实体盘的局:在绑上之前一颗子也放不进去,所以这里才是「棋盘可用」那一刻,钟从这里起步。
    # (Fan 2026-09-20:「我要看到电子棋盘再开始计时」。RK3562 实测建局→绑定隔了 69 秒,
    #  那段时间用户还在标定屏,却已经被扣时。)`start_clock` 幂等,重连再绑不会重置。
    # Set expected board from current game state
    game_state = session.katrain.get_state()
    geometry_pause_epoch = getattr(session.katrain, "local_geometry_pause_epoch", 0)
    calibration = getattr(request.app.state, "geometry_calibration", None)
    geometry_status = calibration.status() if calibration is not None else None
    geometry_revision = geometry_status.get("geometry_revision") if geometry_status is not None else None
    orchestrator = getattr(request.app.state, "physical_play", None)
    if orchestrator is not None:
        orchestrator.on_bind(body.session_id, session)
    else:
        publish_current_expected(
            vision, body.session_id, session, capture_vision_source(vision, body.session_id, session)
        )

    if game_state.get("game_type") == "pvp_local" and not game_state.get("end_result"):
        from katrain.web.core.local_confirmation import local_confirmation_for

        if geometry_status is not None and geometry_status.get("phase") != "ready":
            raise HTTPException(status_code=409, detail="Physical geometry is unavailable")
        if not vision.supports_local_confirmation:
            session.katrain.local_confirmation_state = {"status": "idle", "reason": "unavailable", "points": []}
            session.katrain.update_state()
            raise HTTPException(status_code=409, detail="Full local recognition pipeline is unavailable")
        if vision.local_confirmation_bootstrap_state == "unavailable":
            # This bind is an explicit retry after the player corrected the setup.
            vision.set_local_confirmation_mode(False, session_id=body.session_id, game_id=game_state["game_id"])
        vision.set_local_confirmation_mode(True, session_id=body.session_id, game_id=game_state["game_id"])
        # A true mode transition retires the previous source target. Bootstrap
        # must receive current authority under the new identity before waiting.
        publish_current_expected(
            vision, body.session_id, session, capture_vision_source(vision, body.session_id, session)
        )
        deadline = asyncio.get_running_loop().time() + 8.5
        while not vision.local_confirmation_ready:
            if (
                vision.bound_session_id != body.session_id
                or session.katrain.game.game_id != game_state["game_id"]
                or id(session.katrain.game.current_node) != game_state["current_node_id"]
                or vision.local_confirmation_bootstrap_state == "unavailable"
                or asyncio.get_running_loop().time() >= deadline
            ):
                session.katrain.local_confirmation_state = {"status": "idle", "reason": "unavailable", "points": []}
                session.katrain.update_state()
                raise HTTPException(
                    status_code=409, detail="Reference frame preparation failed; clear the board and retry"
                )
            await asyncio.sleep(0.05)
        if (
            vision.bound_session_id != body.session_id
            or session.katrain.game.game_id != game_state["game_id"]
            or id(session.katrain.game.current_node) != game_state["current_node_id"]
        ):
            raise HTTPException(status_code=409, detail="Local game changed during vision bind")

        def validate_and_resume():
            # Called inside controller.ready's session/game locks, before start_clock.
            if vision.bound_session_id != body.session_id or not vision.local_confirmation_ready:
                raise HTTPException(status_code=409, detail="Physical reference changed during vision bind")
            if calibration is not None:
                current_geometry = calibration.status()
                if (
                    current_geometry.get("phase") != "ready"
                    or current_geometry.get("geometry_revision") != geometry_revision
                ):
                    raise HTTPException(status_code=409, detail="Physical geometry changed during vision bind")
            restored = session.katrain.set_local_geometry_paused(
                False,
                expected_game_id=game_state["game_id"],
                expected_node_id=game_state["current_node_id"],
                expected_epoch=geometry_pause_epoch,
            )
            if not restored:
                raise HTTPException(status_code=409, detail="Local game changed during vision bind")

        local_confirmation_for(session).ready(
            game_state["game_id"], "physical", vision, before_start=validate_and_resume
        )
        with session.lock:
            if vision.bound_session_id != body.session_id or not vision.local_confirmation_ready:
                raise HTTPException(status_code=409, detail="Physical reference changed during vision bind")
            if session.katrain.local_geometry_pause_epoch != geometry_pause_epoch:
                raise HTTPException(status_code=409, detail="Physical geometry changed during vision bind")
            if calibration is not None:
                current_geometry = calibration.status()
                if (
                    current_geometry.get("phase") != "ready"
                    or current_geometry.get("geometry_revision") != geometry_revision
                ):
                    raise HTTPException(status_code=409, detail="Physical geometry changed during vision bind")
    elif session.katrain.start_clock():
        logger.info("Clock started for session %s (vision bound)", body.session_id)

    return {"ok": True, "session_id": body.session_id}


@router.post("/unbind")
async def unbind_session(request: Request):
    """Unbind from current session."""
    request.app.state.vision_bind_generation = getattr(request.app.state, "vision_bind_generation", 0) + 1
    vision = _get_vision(request)
    orchestrator = getattr(request.app.state, "physical_play", None)
    if orchestrator is not None:
        orchestrator.on_unbind()
    vision.unbind_session()
    request.app.state.ranked_vision_binding = None
    _drain_stale_move_queue(request)
    recovery = getattr(request.app.state, "engine_recovery", None)
    if recovery is not None:
        recovery.clear()  # Task 7: an in-flight recovery episode belongs to the unbound game
    return {"ok": True}


@router.post("/sync/reset")
async def reset_sync(request: Request, body: ResetSyncRequest | None = None):
    """Recover vision sync using scoped authority or the legacy reset behavior.

    With session_id and game_id, adopt='digital' republishes the current bound game's
    fresh authority and waits for an exact physical-board acknowledgement. It reconciles
    planner removal/lag state while preserving unrelated pause reasons.

    Without identity fields, digital recovery delegates to the orchestrator's legacy
    digital reset. adopt='physical', or no orchestrator, uses the legacy physical-adopt
    reset so an ignored camera stone remains in the detector baseline.
    """
    orchestrator = getattr(request.app.state, "physical_play", None)
    adopt = body.adopt if body else "digital"
    if body is not None and {"session_id", "game_id"}.intersection(body.model_fields_set):
        if not body.session_id or not body.game_id or adopt != "digital":
            raise HTTPException(status_code=422, detail="Scoped digital recovery requires session_id and game_id")
        if getattr(request.app.state, "vision", None) is None:
            raise HTTPException(status_code=503, detail="Vision worker is unavailable")
        if orchestrator is None:
            raise HTTPException(status_code=409, detail="No bound physical game")
        return await orchestrator.restore_scoped(body.session_id, body.game_id)
    vision = _get_vision(request)
    if orchestrator is not None and adopt != "physical":
        orchestrator.resync()
    else:
        vision.reset_sync()
    return {"ok": True}


@router.post("/deny-stone")
async def deny_stone(request: Request, body: DenyStoneRequest):
    """「不是落子」:用户否认了疑似落子弹窗指的那一格。

    存下那一格此刻的像素;只要它还长成那样,这一格就不再被识别成子,像素一变标签自动失效。
    这取代了旧的 `sync/reset adopt='physical'` —— 那条路把假阳性**收进基线**当成现实,
    还顺手销毁了参考帧,等于在最需要否决的时候自废武功。
    """
    vision = _get_vision(request)
    vision.deny_stone(body.row, body.col)
    return {"ok": True}


@router.post("/setup-mode")
async def enter_setup_mode(request: Request, body: SetupModeRequest):
    """Enter tsumego setup mode with a target board position."""
    vision = _get_vision(request)
    import numpy as np

    target = np.array(body.target_board, dtype=int)
    vision.enter_setup_mode(target, **({"setup_id": body.setup_id} if body.setup_id is not None else {}))
    return {"ok": True}


class MonitorRequest(BaseModel):
    active: bool


class PauseRequest(BaseModel):
    paused: bool


class MoveDetectionRequest(BaseModel):
    armed: bool


class ExpectedBoardRequest(BaseModel):
    board: list[list[int]]  # vision coords, row 0 = top


class MonitorStepRequest(BaseModel):
    monitor: bool | None = None
    paused: bool | None = None
    armed: bool | None = None
    expected_board: list[list[int]] | None = None
    setup_target: list[list[int]] | None = None
    setup_id: str | None = None

    @field_validator("expected_board", "setup_target")
    @classmethod
    def _validate_board_shape(cls, value: list[list[int]] | None) -> list[list[int]] | None:
        if value is None:
            return None
        if len(value) != 19 or any(not isinstance(row, list) or len(row) != 19 for row in value):
            raise ValueError("Board must be a 19x19 matrix")
        return value


class EngineMoveRecoveryRequest(BaseModel):
    session_id: str
    recovery_token: str


@router.post("/monitor")
async def set_monitor(request: Request, body: MonitorRequest):
    """Enable/disable sessionless monitor mode (physical tsumego)."""
    vision = _get_vision(request)
    vision.set_monitor(body.active)
    return {"ok": True, "active": body.active}


@router.post("/pause")
async def set_paused(request: Request, body: PauseRequest):
    """Pause/resume recognition (hint display, try mode).

    Single-owner aggregate boolean: the one page owning monitor mode sends
    `showHint || isTryMode` — do NOT add independent callers (no ref-counting in v1).
    """
    vision = _get_vision(request)
    vision.set_paused(body.paused)
    return {"ok": True, "paused": body.paused}


@router.post("/move-detection")
async def set_move_detection(request: Request, body: MoveDetectionRequest):
    """Arm/disarm monitor-mode move detection (frontend arms only in 'ready' phase)."""
    vision = _get_vision(request)
    vision.set_move_armed(body.armed)
    return {"ok": True, "armed": body.armed}


@router.post("/expected-board")
async def set_expected_board(request: Request, body: ExpectedBoardRequest):
    """Set expected board + rebase move detector (SET_EXPECTED_BOARD does force_sync)."""
    vision = _get_vision(request)
    import numpy as np

    if getattr(vision, "bound_session_id", None):
        raise HTTPException(status_code=409, detail="Bound games use digital authority; use vision resync")
    vision.set_expected_board(np.array(body.board, dtype=int))
    return {"ok": True}


@router.post("/monitor-step")
async def monitor_step(request: Request, body: MonitorStepRequest):
    """Atomically apply monitor-mode state/board transitions in one HTTP call."""
    vision = _get_vision(request)
    if body.expected_board is not None and getattr(vision, "bound_session_id", None):
        raise HTTPException(status_code=409, detail="Bound games use digital authority; use vision resync")
    import numpy as np

    expected_arr = np.array(body.expected_board, dtype=int) if body.expected_board is not None else None
    setup_arr = np.array(body.setup_target, dtype=int) if body.setup_target is not None else None
    apply_fn = getattr(vision, "apply_monitor_step", None)
    if callable(apply_fn):
        apply_fn(
            monitor=body.monitor,
            paused=body.paused,
            armed=body.armed,
            expected_board=expected_arr,
            setup_target=setup_arr,
            setup_id=body.setup_id,
        )
    else:
        if body.monitor is not None:
            vision.set_monitor(body.monitor)
        if body.paused is not None:
            vision.set_paused(body.paused)
        if body.armed is False or (body.armed is True and (expected_arr is not None or setup_arr is not None)):
            vision.set_move_armed(False)
        if setup_arr is not None:
            vision.enter_setup_mode(setup_arr, **({"setup_id": body.setup_id} if body.setup_id is not None else {}))
        if expected_arr is not None:
            vision.set_expected_board(expected_arr)
        if body.armed is True:
            vision.set_move_armed(True)
    return {"ok": True}


@router.post("/engine-move/retry")
async def retry_engine_move(
    request: Request,
    body: EngineMoveRecoveryRequest,
    current_user: User | None = Depends(get_current_user_optional),
):
    """Task 8 (B4/M5/D8): resubmit a stuck engine-tunnel move after Task 7's
    bounded-retry threshold tripped and the recovery dialog came up.

    Token CAS: `_consume_recovery_episode` detaches the episode BEFORE this
    resubmit's `await gateway.play_move(...)` — a concurrent double-click (same
    token) always finds the episode already gone on its second call and gets a
    409; exactly one submission ever reaches the gateway.

    - success -> clear the orchestrator's engine_error reason (resumes detection
      via the pause-reasons mechanism) and {"ok": true}.
    - failure again -> `tracker.trip_now(...)` re-trips a FRESH token immediately
      (no bounded-attempts count for an explicit user retry — see engine_recovery.py),
      re-arms the orchestrator's engine_error context with it (detection stays
      paused throughout — never resumed mid-retry), HTTP 200 {"ok": false, "detail",
      "recovery_token": <new>}.
    - game_ended -> clear the recovery pause, record the terminal game for its
      session owner, and return {"ok": true, "game_ended": true}.
    """
    episode = _consume_recovery_episode(request, body, current_user)
    tracker = request.app.state.engine_recovery
    orchestrator = getattr(request.app.state, "physical_play", None)
    gateway = getattr(request.app.state, "platform_gateway", None)
    col, row = episode.coords

    try:
        if gateway is None:
            raise RuntimeError("Platform gateway not available")
        await gateway.play_move(body.session_id, col, row, user_id=0)
    except Exception as e:
        from katrain.web.platforms.gateway import PlatformMoveRejectedError

        if isinstance(e, PlatformMoveRejectedError) and e.reason == "game_ended":
            # Import here to avoid the server/router import cycle during package setup.
            from katrain.web.server import _record_platform_engine_game_off_request

            if orchestrator is not None:
                orchestrator.clear_engine_error()
            manager = getattr(request.app.state, "session_manager", None)
            try:
                session = manager.get_session(body.session_id) if manager is not None else None
            except KeyError:
                session = None
            if session is not None:
                await _record_platform_engine_game_off_request(session, request.app)
            return {"ok": True, "game_ended": True}
        new_episode = tracker.trip_now(game_id=episode.game_id, coords=episode.coords, detail=str(e))
        if orchestrator is not None:
            orchestrator.enter_engine_error(episode.coords, new_episode.recovery_token)
        return {"ok": False, "detail": str(e), "recovery_token": new_episode.recovery_token}

    tracker.on_success()
    if orchestrator is not None:
        orchestrator.clear_engine_error()
    return {"ok": True}


@router.post("/engine-move/cancel")
async def cancel_engine_move(
    request: Request,
    body: EngineMoveRecoveryRequest,
    current_user: User | None = Depends(get_current_user_optional),
):
    """Task 8: give up retrying the stuck move and wait for the PHYSICAL stone at
    its coords to be removed instead (awaiting_removal). Detection stays paused
    throughout; the orchestrator's tick loop keeps running a narrow board-equality
    check each tick (see PhysicalPlayOrchestrator._tick_awaiting_removal /
    `_run`'s dispatch) rather than a full LED reconciliation or nothing at all.

    Returns immediately — resolution (stone removed + board matches digital for N
    stable ticks) is asynchronous, signaled later via a `physical_engine_error_resolved`
    broadcast that the frontend uses to close the waiting UI."""
    episode = _consume_recovery_episode(request, body, current_user)
    orchestrator = getattr(request.app.state, "physical_play", None)
    if orchestrator is not None:
        orchestrator.enter_awaiting_removal(episode.coords)
    return {"ok": True, "awaiting_removal": True}


@router.post("/review/confirm")
async def confirm_review_move(
    request: Request,
    body: VisionReviewConfirmRequest,
    current_user: User | None = Depends(get_current_user_optional),
):
    """Unified manual review confirmation sharing the server physical submission guard."""
    from katrain.web.server import submit_physical_review_move

    _get_vision(request)
    user_id = current_user.id if current_user is not None else 0
    return await submit_physical_review_move(
        request.app,
        body.session_id,
        body.coords,
        expected_node_id=body.expected_node_id,
        expected_color=body.expected_color,
        source=body.source,
        user_id=user_id,
        current_user=current_user,
        binding_epoch=body.binding_epoch,
        expected_revision=body.expected_revision,
        observation_seq=body.observation_seq,
        conflict_id=body.conflict_id,
    )


@router.post("/review/resample")
async def resample_review_conflict(
    request: Request,
    body: VisionReviewResampleRequest | None = None,
):
    """Clear active move-conflict state and resample from fresh frames."""
    vision = _get_vision(request)
    if body is not None and body.session_id is not None:
        if getattr(vision, "bound_session_id", None) != body.session_id:
            raise HTTPException(status_code=409, detail="Vision is not bound to this session")
    resample = getattr(vision, "resample_conflict", None)
    if callable(resample):
        resample()
    return {"ok": True}
