"""Geometry lock endpoint — empty-board zero-touch calibration (plan §3.3).

POST /geometry/lock: (optionally) blackout the LED, grab an empty-board burst,
run the ported autocal pipeline, self-check the board is empty, and persist the
lock (npz + sidecar). Depends on CaptureService (P3); LED blackout depends on
P2 and degrades gracefully if the LED service isn't running.
"""

import asyncio
import logging
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel

router = APIRouter()
log = logging.getLogger("katrain_web")

DEFAULT_GEOMETRY_PATH = Path("~/.katrain/geometry_lock.npz").expanduser()

# While a calibration is running, its LED flashing + fresh-frame capture + status poll are
# fighting for the SBC's 4 cores. Throttling the raw preview to ~2fps for that window frees
# the JPEG encode (backend) and decode (kiosk chromium) so the flash loop and progress
# counter stay responsive (the "卡在 N/13" freeze); the preview returns to 5fps afterwards.
_ACTIVE_CALIBRATION_PHASES = frozenset(
    {
        "waiting_empty",
        "waiting_stable",
        "converging_exposure",
        "dark_reference",
        "flashing_corners",
        "verifying",
        "building_baseline",
        "obstructed",
        "lighting_paused",
        "lighting_rechecking",
    }
)
_STREAM_INTERVAL_ACTIVE_S = 0.5
_STREAM_INTERVAL_IDLE_S = 0.2
_SNAPSHOT_FRAME_WAIT_S = 0.2
_SNAPSHOT_RETRY_INTERVAL_S = 0.025


def _stream_interval_s(phase: str) -> float:
    return _STREAM_INTERVAL_ACTIVE_S if phase in _ACTIVE_CALIBRATION_PHASES else _STREAM_INTERVAL_IDLE_S


def _calibration_phase(request) -> str:
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is None:
        return ""
    try:
        return calibration.status().get("phase", "")
    except Exception:
        return ""


class GeometryCalibrateRequest(BaseModel):
    trigger: str = "manual"
    empty_confirmed: bool = False


def _get_capture(request: Request):
    cap = getattr(request.app.state, "capture", None)
    if cap is None:
        raise HTTPException(status_code=404, detail="Capture service not enabled")
    return cap


def _geometry_snapshot(request: Request):
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is not None:
        calibration_status = calibration.status()
        return (
            getattr(calibration, "current_lock", None),
            calibration_status.get("phase", "required"),
            int(calibration_status.get("geometry_revision", 0)),
        )
    lock = getattr(request.app.state, "geometry", None)
    return lock, "ready" if lock is not None else "required", 0


def _downscale(frame, scale: int):
    """按屏上的显示尺寸编码。标定屏只把画面显示成 ~514 px 宽,原样推 1920x1080 / 1056x1056
    等于让 katrain 白编码、让浏览器在主线程上白解码(RK3562 实测:标定收尾 19 s 里页面主线程
    6.8 s 花在 JS 以外的浏览器内部工作,JS 合计 <2%)。"""
    scale = max(1, min(int(scale), 8))
    if scale == 1:
        return frame
    import cv2

    h, w = frame.shape[:2]
    return cv2.resize(frame, (max(1, w // scale), max(1, h // scale)), interpolation=cv2.INTER_AREA)


def _encode_warped_frame(frame, lock, scale: int = 1) -> bytes:
    import cv2

    from katrain.vision.config import DEFAULT_MARGIN_CELLS
    from katrain.vision.warp import warp_with_margin

    # Match the recognition path (worker_inprocess uses warp_with_margin too): warp WITH a 1-cell
    # board margin so the 俯视矫正 preview shows wood around the grid — not flush to the outermost
    # lines — and looks identical to what the detector actually sees. The overlay insets to match
    # via layout.warped_margin_cells (see geometry_layout / buildWarpedGeometryModel).
    warped = warp_with_margin(frame, lock.M, int(lock.out_size), margin_cells=DEFAULT_MARGIN_CELLS)
    ok, jpeg = cv2.imencode(".jpg", _downscale(warped, scale), [cv2.IMWRITE_JPEG_QUALITY, 65])
    if not ok:
        raise RuntimeError("failed to encode warped geometry frame")
    return jpeg.tobytes()


def _encode_raw_frame(frame, scale: int = 1) -> bytes | None:
    import cv2

    ok, jpeg = cv2.imencode(".jpg", _downscale(frame, scale), [cv2.IMWRITE_JPEG_QUALITY, 65])
    return jpeg.tobytes() if ok else None


def _capture_and_encode_stream_frame(capture, scale: int) -> bytes | None:
    """Grab one frame and JPEG-encode it for the raw MJPEG preview (worker thread)."""
    frame = capture.read_frame()
    if frame is None:
        return None
    return _encode_raw_frame(frame, scale)


def _capture_and_encode_warped_frame(capture, lock, scale: int) -> bytes | None:
    """Grab one frame and warp+JPEG-encode it for the warped MJPEG preview (worker thread)."""
    frame = capture.read_frame()
    if frame is None:
        return None
    return _encode_warped_frame(frame, lock, scale)


def _capture_snapshot_jpeg(
    request: Request,
    capture,
    *,
    lock,
    current_revision: int | None,
    scale: int,
) -> bytes | None:
    """Acquire one fresh frame (with bounded retry) and JPEG-encode it (worker thread)."""
    # Hub preview reads are nonblocking while a fresh capture owns its lifecycle.
    # Bound retry waiting here; the existing capture call itself may still block.
    deadline = time.monotonic() + _SNAPSHOT_FRAME_WAIT_S
    while True:
        connected = getattr(capture, "is_connected", None)
        if connected is not None and not (connected() if callable(connected) else connected):
            frame = None
            break
        frame = capture.read_frame()
        if frame is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(_SNAPSHOT_RETRY_INTERVAL_S, remaining))

    if lock is not None:
        latest_lock, latest_phase, latest_revision = _geometry_snapshot(request)
        if latest_lock is not lock or latest_phase in _ACTIVE_CALIBRATION_PHASES or latest_revision != current_revision:
            raise HTTPException(status_code=409, detail="geometry_not_available")
    if frame is None:
        return None
    if lock is not None:
        return _encode_warped_frame(frame, lock, scale)
    return _encode_raw_frame(frame, scale)


def _capture_geometry_layout(capture, lock, phase: str, revision: int) -> dict | None:
    """Grab one frame and assemble the geometry layout payload off the event loop."""
    frame = capture.read_frame()
    if frame is None:
        return None
    from katrain.vision.config import DEFAULT_MARGIN_CELLS

    height, width = frame.shape[:2]
    corner_specs = (
        (0, 0, "左上"),
        (0, 18, "右上"),
        (18, 18, "右下"),
        (18, 0, "左下"),
    )
    corners = [
        {
            "row": row,
            "col": col,
            "label": label,
            "x": float(point[0]),
            "y": float(point[1]),
        }
        for (row, col, label), point in zip(corner_specs, lock.corners)
    ]
    return {
        "revision": revision,
        "phase": phase,
        "stale": phase != "ready",
        "frame": {"width": int(width), "height": int(height)},
        "out_size": int(lock.out_size),
        # Margin (in grid cells) the warped-stream is rendered with, so the client overlay can
        # inset the grid to match the wood border. Mirrors DEFAULT_MARGIN_CELLS in _encode_warped_frame.
        "warped_margin_cells": float(DEFAULT_MARGIN_CELLS),
        "corners": corners,
        "points": lock.points.astype(float).tolist(),
        # 这把锁是不是外框重定位出来的。上板精度闸拿 corners 当 LED 13 点的金标准 ——
        # 重定位过的锁就是被测的外框法自己,拿它当参照等于自己比自己。
        "relocated_by": (getattr(lock, "diag", None) or {}).get("relocated_by"),
        # corners/points 所在的分辨率(旧锁为 null)。与上面的 frame(本次取的帧)不一定相同。
        "source": {"width": getattr(lock, "source_width", None), "height": getattr(lock, "source_height", None)},
    }


def _mjpeg_part(payload: bytes) -> bytes:
    return (
        b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
        + str(len(payload)).encode()
        + b"\r\n\r\n"
        + payload
        + b"\r\n"
    )


@router.post("/calibrate", status_code=status.HTTP_202_ACCEPTED)
async def geometry_calibrate(request: Request, body: GeometryCalibrateRequest):
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is None:
        raise HTTPException(status_code=404, detail="LED geometry calibration not enabled")
    try:
        calibration.start(trigger=body.trigger, empty_confirmed=body.empty_confirmed)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        from katrain.web.core.geometry_calibration_service import CalibrationBusy

        if isinstance(exc, CalibrationBusy):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise
    return calibration.status()


@router.post("/cancel")
async def geometry_cancel(request: Request):
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is None:
        raise HTTPException(status_code=404, detail="LED geometry calibration not enabled")
    calibration.cancel()
    return calibration.status()


@router.post("/recheck-lighting")
async def geometry_recheck_lighting(request: Request):
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is None:
        raise HTTPException(status_code=404, detail="LED geometry calibration not enabled")
    try:
        return calibration.recheck_lighting()
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/confirm-existing")
async def geometry_confirm_existing(request: Request):
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is None:
        raise HTTPException(status_code=404, detail="LED geometry calibration not enabled")
    try:
        return calibration.confirm_existing()
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/relocate")
async def geometry_relocate(request: Request):
    """外框重定位(不亮灯,盘上有子也能跑)。漂移或取消之后的人工出口。"""
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is None:
        raise HTTPException(status_code=404, detail="geometry calibration not enabled")
    from katrain.web.core.geometry_calibration_service import CalibrationBusy  # 与 /calibrate 同一种写法

    try:
        # 三帧取图 + 三次外框检测是 OpenCV 重活:放进线程,别卡住事件循环(同文件 /lock 也这么做,:276)。
        # RK3562 上同步跑会把状态轮询和别的 API 一起冻住。
        return await asyncio.to_thread(calibration.relocate, trigger="manual")
    except CalibrationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        # 找不到外框 / 朝向分不清 / 挪得太远 / 此刻不在可用的三态 —— 是这次请求做不到,不是服务坏了。
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _with_vision_capabilities(request: Request, result: dict) -> dict:
    capabilities = result.setdefault("capabilities", {})
    vision = getattr(request.app.state, "vision", None)
    try:
        if vision is None:
            raise RuntimeError("vision unavailable")
        vision.refresh_status()
        capabilities.update(
            model_ready=bool(vision._latest_status.model_ready),
            recognition_ready=bool(vision._latest_status.recognition_ready),
        )
    except Exception:
        capabilities.update(model_ready=False, recognition_ready=False)
    return result


@router.post("/preflight")
async def geometry_preflight(request: Request):
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is None:
        raise HTTPException(status_code=404, detail="geometry calibration not enabled")
    from katrain.web.core.geometry_calibration_service import CalibrationBusy

    try:
        result = await asyncio.to_thread(calibration.preflight)
    except CalibrationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    result["status"] = _with_vision_capabilities(request, result["status"])
    capabilities = result["status"]["capabilities"]
    if not all(capabilities.get(key) is True for key in ("camera_ready", "model_ready", "recognition_ready")):
        result["ready"] = False
        result["reason"] = result.get("reason") or "recognition_unavailable"
    if (
        result["status"].get("phase") != "ready"
        or result["status"].get("locked") is not True
        or result["status"].get("session_calibrated") is not True
    ):
        result["ready"] = False
        result["reason"] = result.get("reason") or "geometry_required"
    return result


@router.get("/stream")
async def geometry_stream(request: Request, scale: int = 1):
    capture = _get_capture(request)

    async def generate():
        while True:
            payload = await asyncio.to_thread(_capture_and_encode_stream_frame, capture, scale)
            if payload is not None:
                yield _mjpeg_part(payload)
            await asyncio.sleep(_stream_interval_s(_calibration_phase(request)))

    return StreamingResponse(generate(), media_type="multipart/x-mixed-replace;boundary=frame")


@router.get("/snapshot")
async def geometry_snapshot(request: Request, view: str = "raw", scale: int = 1, revision: int | None = None):
    """Serve one fresh frame so the kiosk can pull without an MJPEG display queue."""
    capture = _get_capture(request)
    if view not in {"raw", "warped"}:
        raise HTTPException(status_code=400, detail="invalid_view")
    lock = None
    current_revision = None
    if view == "warped":
        lock, phase, current_revision = _geometry_snapshot(request)
        if (
            lock is None
            or phase in _ACTIVE_CALIBRATION_PHASES
            or (revision is not None and revision != current_revision)
        ):
            raise HTTPException(status_code=409, detail="geometry_not_available")

    jpeg = await asyncio.to_thread(
        _capture_snapshot_jpeg,
        request,
        capture,
        lock=lock,
        current_revision=current_revision,
        scale=scale,
    )
    if jpeg is None:
        raise HTTPException(status_code=503, detail="camera_frame_not_available")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@router.get("/layout")
async def geometry_layout(request: Request):
    capture = _get_capture(request)
    lock, phase, revision = _geometry_snapshot(request)
    if lock is None:
        raise HTTPException(status_code=409, detail="geometry_not_available")
    layout = await asyncio.to_thread(_capture_geometry_layout, capture, lock, phase, revision)
    if layout is None:
        raise HTTPException(status_code=503, detail="camera_frame_not_available")
    return layout


@router.get("/warped-stream")
async def geometry_warped_stream(request: Request, scale: int = 1):
    capture = _get_capture(request)
    lock, _phase, _revision = _geometry_snapshot(request)
    if lock is None:
        raise HTTPException(status_code=409, detail="geometry_not_available")

    async def generate():
        while not await request.is_disconnected():
            payload = await asyncio.to_thread(_capture_and_encode_warped_frame, capture, lock, scale)
            if payload is not None:
                yield _mjpeg_part(payload)
            await asyncio.sleep(0.2)

    return StreamingResponse(generate(), media_type="multipart/x-mixed-replace;boundary=frame")


def _run_lock(capture, led_cleared: bool):
    """Blocking work: burst grab + autocal + save. Run in a worker thread."""
    from katrain.vision.geometry_lock import lock_geometry_from_frames, save_geometry_lock

    frames = capture.grab_burst(n=8)
    if not frames:
        return {"ok": False, "reason": "no_frames"}
    lock = lock_geometry_from_frames(frames)
    if lock is None:
        return {"ok": False, "reason": "coarse_detection_failed"}
    if not lock.empty_self_check_ok:
        return {
            "ok": False,
            "reason": "non_empty_baseline",
            "confidence": lock.confidence,
            "empty_self_check": {"black": lock.empty_black, "white": lock.empty_white},
        }
    if lock.confidence < 0.80:
        return {
            "ok": False,
            "reason": "low_confidence",
            "confidence": lock.confidence,
            "nmatch": lock.nmatch,
            "empty_self_check": {"black": lock.empty_black, "white": lock.empty_white},
            "led_cleared": led_cleared,
        }
    save_geometry_lock(lock, DEFAULT_GEOMETRY_PATH)
    return {
        "ok": True,
        "confidence": lock.confidence,
        "nmatch": lock.nmatch,
        "empty_self_check": {"black": lock.empty_black, "white": lock.empty_white},
        "led_cleared": led_cleared,
        "_lock": lock,
    }


@router.post("/lock")
async def geometry_lock(request: Request):
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is not None:
        try:
            calibration.start(trigger="legacy", empty_confirmed=True)
        except Exception as exc:
            from katrain.web.core.geometry_calibration_service import CalibrationBusy

            if isinstance(exc, CalibrationBusy):
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise
        await asyncio.to_thread(calibration.wait, 30)
        return calibration.status()

    capture = _get_capture(request)

    # Prerequisite (plan §3.3): LED off so it doesn't pollute the empty baseline.
    led = getattr(request.app.state, "led", None)
    led_cleared = False
    if led is not None:
        try:
            res = led.clear(strict=True)
            led_cleared = bool(res.get("ok"))
        except Exception as e:  # pragma: no cover - defensive
            log.warning("geometry lock: led.clear failed: %s", e)
    # If LED unavailable, degrade: the frontend asks the operator to confirm the
    # board is empty and the LED is off before calling this.

    result = await asyncio.to_thread(_run_lock, capture, led_cleared)
    lock = result.pop("_lock", None)
    if lock is not None:
        request.app.state.geometry = lock
    return result


@router.get("/status")
async def geometry_status(request: Request):
    calibration = getattr(request.app.state, "geometry_calibration", None)
    if calibration is not None:
        return _with_vision_capabilities(request, calibration.status())
    lock = getattr(request.app.state, "geometry", None)
    led = getattr(request.app.state, "led", None)
    capabilities = {"led_ready": led.is_board_connected() if led is not None else None}
    if lock is None:
        return {"locked": False, "capabilities": capabilities}
    return {
        "locked": True,
        "capabilities": capabilities,
        "confidence": getattr(lock, "confidence", None),
        "out_size": getattr(lock, "out_size", None),
    }
