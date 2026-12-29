"""Asynchronous lifecycle for LED-anchor geometry calibration."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
import time
from contextlib import nullcontext
from functools import wraps
from pathlib import Path

import numpy as np

from katrain.vision.camera import (
    CAMERA_AUTO_EXPOSURE_MANUAL,
    CAMERA_AUTO_EXPOSURE_ON,
    _auto_exposure_readback_matches,
)
from katrain.vision.geometry_lock import save_geometry_lock
from katrain.vision.calibration_stability import CalibrationStabilityGate, check_grid_lighting
from katrain.vision.exposure_suppression import (
    ExposureMetrics,
    ExposureSuppressionPlanner,
    SuppressionResult,
    WHOLE_CLIP_TARGET_MAX,
    classify_suppression_metrics,
    hard_gates_pass,
    is_in_convergence_band,
    needs_suppression,
)
from katrain.vision.led_geometry_calibrator import (
    CalibrationInterrupted,
    FivePointLedGeometryCalibrator,
    LightingInterrupted,
    check_frame_exposure,
    probe_frame_exposure,
)
from katrain.web.core.hardware_vision_state import CAMERA_STRATEGY_HARDWARE_AUTO_THEN_LOCK

logger = logging.getLogger(__name__)

# 保留旧名供现有调用者；值由 camera.py 单点定义。板上实测：3.0 是硬件
# AE，1.0 是手动；常见的 OpenCV 0.25 别名在这个 V4L2 后端会被拒绝。
CAMERA_AUTO_EXPOSURE_OFF = CAMERA_AUTO_EXPOSURE_MANUAL


# 漂移之后要不要**自动**用外框找回几何(不亮灯)。
#
# **默认关,等一条上板闸**:满盘下外框法的几何误差要 < 0.12 格(按 19×19 网格最大误差量,
# 见 Task 8b)。在没量之前打开它,等于让一个没验过精度的矩阵去指挥识别 —— 症状会是
# 「偶尔串位」,比直接降级更难查。翻成 True 要和上板结果写在同一次提交里
# (见 track 的 board-checklist.md 第 1–2 项);翻之前还要先有「识别栅栏」(PRD §4 V1-c)。
# 写成源码里的字面量而不是 env:闸只看得见源码。
AUTO_RELOCATE_ON_DRIFT = False

# 用户按的「对齐外框」只在这三态可用:ready 下会拿低精度外框锁换掉好锁,
# required 下会绕过「沿用上次标定」。
_RELOCATABLE_PHASES = frozenset({"degraded", "cancelled", "failed"})


class CalibrationBusy(RuntimeError):
    pass


class CalibrationCancelled(RuntimeError):
    """Cancellation accepted before the durable publication boundary."""


class CalibrationBoardMoved(RuntimeError):
    """Confirmed LED points no longer align with the newly stable board."""


class LegacyPublishRollbackError(RuntimeError):
    """Legacy geometry publication failed and its previous files could not be restored."""


def _hardware_transaction(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._hardware_use():
            return method(self, *args, **kwargs)

    return guarded


class GeometryCalibrationService:
    ACTIVE_PHASES = {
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

    # 标定入口那次曝光收敛的边界。用户正站在标定屏前等,不能无限等:超了就带着当前
    # 曝光继续往下走 —— 真收不回来,后面的曝光闸会诚实拒绝,不会伪装成功。
    # 步数预算 = 20 x 1s = **20 秒**,依据是板上实测,不是拍的:rk3562 2026-09-02 夜间,
    # 把曝光钉到极暗(exposure_absolute=50 ⇒ bright=1)再开硬件 AE 计时,
    # +5s 仍是 1、+10s 仍是 1、+15s 已回到 141 ⇒ **从极端值回到带内要 10-15 秒**
    # (journal 采样粒度 5s,真值在这个区间内)。原来的 6 秒会直接撞上限。
    # ⚠️ 这条实测只量了「暗 → 亮」一个方向,而生产上真正的场景是「过曝 → 带内」,
    # 方向相反。缩短积分时间通常比拉长快(拉长要防振荡所以走缓坡),所以生产方向
    # 很可能更快 —— 但那是推断不是测量,所以上限按**测到的那个方向**定。
    EXPOSURE_CONVERGE_MAX_STEPS = 20
    EXPOSURE_CONVERGE_POLL_S = 1.0
    # 墙钟只是**兜底**,防的是单次取帧阻塞(camera.grab_fresh 自己的 timeout 是 2.0s,
    # 20 步全卡满就是 60 秒)。它**必须大于步数预算**,否则会悄悄变成真正的那道闸,
    # 而 outcome 会报 timeout 而不是 max_steps —— 两个上限并存时小的那个说了算,
    # 这正是上一版 12s < 20s 会踩的坑。
    EXPOSURE_CONVERGE_TIMEOUT_S = 30.0
    # HBV 硬件 AE 在日光下可稳定于 172；这仍可用于标定差分。
    EXPOSURE_TARGET_LO = 120.0
    EXPOSURE_TARGET_HI = 190.0
    # Hardware auto-then-lock runs inside the camera reader. During convergence,
    # grab_fresh can time out with the same cached frame; a frame count is not a
    # control-completion deadline. None means pending, not a failed driver readback.
    EXPOSURE_CONTROL_VERIFY_TIMEOUT_S = 30.0
    EXPOSURE_CONTROL_VERIFY_POLL_S = 0.05
    EXPOSURE_CLIP_TARGET_MAX = WHOLE_CLIP_TARGET_MAX
    EXPOSURE_SUPPRESS_SETTLE_MS = 250.0
    EXPOSURE_SUPPRESS_TIMEOUT_S = 10.0

    def __init__(
        self,
        *,
        led,
        capture,
        save_path=None,
        persist_state=None,
        initial_lock=None,
        on_success=None,
        on_degraded=None,
        on_suspend=None,
        on_resume=None,
        calibrator_factory=FivePointLedGeometryCalibrator,
        drift_needed=None,  # develop 275625ec 加的,原样保留
        selector=None,
        auto_relocate=AUTO_RELOCATE_ON_DRIFT,
        restore_auto_exposure_on_success=False,
        allow_existing_reuse=True,
        recovery_gate=None,
        on_guidance_seeded=None,
        on_exposure_handoff=None,
    ):
        self.recovery_gate = recovery_gate
        self.led = led
        self.capture = capture
        self.restore_auto_exposure_on_success = restore_auto_exposure_on_success
        self.allow_existing_reuse = allow_existing_reuse
        self.on_guidance_seeded = on_guidance_seeded
        self.on_exposure_handoff = on_exposure_handoff
        self._full_calibration_completed = False
        # 有人用摄像头时才做漂移检测(每次 ~0.5 s CPU)。None = 一直检测(旧行为)。
        self._drift_needed = drift_needed
        if save_path is None and persist_state is None:
            raise ValueError("save_path or persist_state is required")
        self.save_path = Path(save_path).expanduser() if save_path is not None else None
        self.persist_state = persist_state
        self.current_lock = initial_lock
        # Geometry-only runtime/UI notification. Durable geometry + exposure publication
        # belongs to persist_state and is already committed before this callback runs.
        self.on_success = on_success or (lambda _lock: None)
        # Called once when drift flips a ready lock to degraded — used to invalidate the
        # downstream vision worker so it stops recognizing on a stale (shifted) warp.
        self.on_degraded = on_degraded or (lambda: None)
        # Suspend/resume the downstream vision worker around a calibration run. The RKNN
        # worker otherwise keeps warping+CLAHE+detecting (~1 core) on a board that is being
        # re-locked — pointless work that starves the calibration compute, the status poll,
        # and the kiosk UI (the "卡在 N/13" freeze). on_resume re-pushes the live lock so a
        # failed/cancelled run keeps recognising on the previous geometry.
        self.on_suspend = on_suspend or (lambda: None)
        self.on_resume = on_resume or (lambda: None)
        self.calibrator_factory = calibrator_factory
        self._lock = threading.Lock()
        self._monitor_update_lock = threading.Lock()
        self._monitor_reset_pending = None
        self._preflighting = False
        self._cancel_event = threading.Event()
        self._lighting_recheck = threading.Event()
        self._publish_started = False
        self._thread = None
        self._geometry_revision = 0
        self._detected_anchors = []
        self._stability_last_seq = -1
        self._stability_last_ts = 0.0
        self._suppressed_exposure: float | None = None
        self._whole_suppression_exhausted: bool = False
        self._drift_monitor = None
        self._drift_stop = threading.Event()
        # 外框重定位(V1)。selector 懒建(_get_selector);_relocating 是「正在重定位」的互斥标志,
        # 读写都在 self._lock 里,从占住到交付完成一直持有 —— start / confirm_existing / relocate 见到它一律拒绝。
        self.selector = selector
        self.auto_relocate = auto_relocate
        self._relocating = False
        self._drift_thread = threading.Thread(target=self._drift_loop, daemon=True, name="geometry-drift")
        self._drift_thread.start()
        self._status = {
            "phase": "required",
            "progress": {"current": 0, "total": 5},
            "pause_reason": None,
            "grid_warning": None,
            "session_calibrated": False,
            "last_valid": initial_lock is not None,
            "trigger": None,
            "error": None,
            "stopped_phase": None,
            "metrics": {},
            "relocate_error": None,  # 最近一次重定位为什么没成(字符串);metrics 是数值型,不放这里
            # current_lock 已知对不上盘(降级过)。phase 会被之后的 start → cancel / failed 覆盖掉,
            # 这一位不会:它只在 current_lock 被换掉时清零。confirm_existing 靠它拒绝把挪动前的锁沿用回来。
            "lock_moved": False,
        }

    def _get_selector(self):
        if self.selector is None:
            from katrain.vision.calibration_registry import build_default_selector

            self.selector = build_default_selector()
        return self.selector

    def start(self, *, trigger: str, empty_confirmed: bool) -> None:
        use = self._hardware_use()
        try:
            self._start_with_hardware_use(use, trigger=trigger, empty_confirmed=empty_confirmed)
        except BaseException:
            use.__exit__(None, None, None)
            raise

    def _hardware_use(self):
        if self.recovery_gate is None:
            return nullcontext()
        use = self.recovery_gate.try_use()
        if use is None:
            raise CalibrationBusy("USB hardware recovery in progress")
        return use

    def _run_with_hardware_use(self, use):
        with use:
            self._run()

    def _start_with_hardware_use(self, use, *, trigger, empty_confirmed):
        if self.led is None:
            raise ValueError("LED is required for geometry calibration")
        if not empty_confirmed:
            raise ValueError("empty board confirmation is required")
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise CalibrationBusy("geometry calibration already running")
            if self._relocating or self._preflighting:
                raise CalibrationBusy("geometry relocation in progress")
            self._cancel_event = threading.Event()
            self._lighting_recheck = threading.Event()
            self._publish_started = False
            self._drift_monitor = None
            self._detected_anchors = []
            self._status.update(
                phase="waiting_empty",
                progress={"current": 0, "total": 5},
                pause_reason=None,
                grid_warning=None,
                trigger=trigger,
                error=None,
                stopped_phase=None,
                metrics={},
                relocate_error=None,
            )
            self._thread = threading.Thread(
                target=self._run_with_hardware_use, args=(use,), daemon=True, name="geometry-calibration"
            )
            try:
                self._thread.start()
            except BaseException:
                self._thread = None
                raise

    def cancel(self) -> None:
        with self._lock:
            if not self._publish_started:
                self._cancel_event.set()
                self._lighting_recheck.set()
        if self.led is not None:
            try:
                self.led.clear(strict=True)
            except Exception:
                pass

    def stop(self) -> None:
        self.cancel()
        self.wait(timeout=5)
        self._drift_stop.set()
        self._drift_thread.join(timeout=2)

    def recheck_lighting(self) -> dict:
        with self._lock:
            if self._status["phase"] != "lighting_paused":
                raise ValueError("lighting is not paused")
            self._status["phase"] = "lighting_rechecking"
            self._lighting_recheck.set()
        return self.status()

    def wait(self, timeout=None) -> bool:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            return not thread.is_alive()
        return True

    def board_operation_in_progress(self) -> bool:
        """Whether the board is reserved for geometry capture or verification."""
        with self._lock:
            return (self._thread is not None and self._thread.is_alive()) or self._relocating or self._preflighting

    def status(self) -> dict:
        with self._lock:
            status = {
                **self._status,
                "progress": dict(self._status["progress"]),
                "metrics": dict(self._status["metrics"]),
                "detected_anchors": [dict(anchor) for anchor in self._detected_anchors],
                "geometry_revision": self._geometry_revision,
            }
        status["ok"] = status["phase"] == "ready"
        status["locked"] = self.current_lock is not None
        status["confidence"] = getattr(self.current_lock, "confidence", None)
        status["out_size"] = getattr(self.current_lock, "out_size", None)
        status["capabilities"] = {
            "camera_ready": self._is_ready(self.capture),
            "led_ready": self.led.is_board_connected() if self.led is not None else None,
            "geometry_ready": self.current_lock is not None and status["session_calibrated"],
        }
        return status

    # 取消过的运行也能沿用:取消时服务端什么都没丢(current_lock 还在,on_resume 已把识别
    # 恢复到旧几何),缺的只是把 phase 拉回 ready 的入口。**degraded 不在表里** ——
    # 那一态是「这份几何已知是错的」,它的出路是重定位(relocate),不是确认沿用。
    _REUSABLE_PHASES = frozenset({"required", "failed", "cancelled"})

    PREFLIGHT_TIMEOUT_S = 8.0

    @_hardware_transaction
    def preflight(self) -> dict:
        """Check the existing reference against fresh, still camera frames on demand."""
        from katrain.vision.motion_filter import MotionFilter

        started = time.monotonic()
        deadline = started + self.PREFLIGHT_TIMEOUT_S
        with self._lock:
            if self._preflighting or self._relocating or (self._thread is not None and self._thread.is_alive()):
                raise CalibrationBusy("geometry operation in progress")
            available = (
                self._status["phase"] == "ready"
                and self._status["session_calibrated"]
                and not self._status["lock_moved"]
                and self.current_lock is not None
                and self._drift_monitor is not None
            )
            if available:
                self._preflighting = True
                lock, revision, monitor = self.current_lock, self._geometry_revision, self._drift_monitor
        if not available:
            return {"ready": False, "reason": "geometry_required", "status": self.status()}

        reason = "timeout"
        stable_count = 0
        drift_count = 0
        last_seq, last_ts = -1, started
        motion = MotionFilter()
        first_frame = True
        try:
            if not self._is_ready(self.capture):
                reason = "camera_unavailable"
            else:
                while time.monotonic() < deadline:
                    if not self._is_ready(self.capture):
                        reason = "camera_unavailable"
                        break
                    frame, seq, ts = self.capture.grab_fresh(
                        after_ts=last_ts, settle_ms=0.0, timeout=min(0.5, max(0.0, deadline - time.monotonic()))
                    )
                    if time.monotonic() >= deadline:
                        break
                    with self._lock:
                        current = (
                            self._status["phase"] == "ready"
                            and self.current_lock is lock
                            and self._geometry_revision == revision
                            and self._drift_monitor is monitor
                        )
                    if not current:
                        reason = "stale_geometry"
                        break
                    if frame is None:
                        reason = "camera_unavailable"
                        break
                    if seq is None or ts is None or seq <= last_seq or ts <= last_ts:
                        stable_count = 0
                        drift_count = 0
                        reason = "stale_frame"
                        continue
                    last_seq, last_ts = seq, ts
                    still = motion.is_stable(frame)
                    if time.monotonic() >= deadline:
                        reason = "timeout"
                        break
                    if first_frame:
                        first_frame = False
                        continue
                    if not still:
                        stable_count = 0
                        drift_count = 0
                        reason = "motion"
                        continue
                    if not self._monitor_update_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                        reason = "timeout"
                        break
                    try:
                        if time.monotonic() >= deadline:
                            reason = "timeout"
                            break
                        if self._monitor_reset_pending is monitor:
                            monitor.reset_streak()
                            self._monitor_reset_pending = None
                        drift = monitor.update(frame)
                    finally:
                        self._monitor_update_lock.release()
                    if time.monotonic() >= deadline:
                        reason = "timeout"
                        break
                    if drift.response < 0.05:
                        stable_count = 0
                        drift_count = 0
                        reason = "low_correlation"
                        continue
                    if drift.shift_cells > monitor.threshold_cells:
                        stable_count = 0
                        drift_count += 1
                        reason = "drift_pending"
                    else:
                        drift_count = 0
                    if drift_count >= max(3, monitor.consecutive_frames) and drift.degraded:
                        if time.monotonic() >= deadline:
                            reason = "timeout"
                            break
                        self._apply_drift(drift, monitor=monitor)
                        if self.status()["phase"] == "degraded":
                            logger.warning(
                                "geometry preflight degraded source=preflight revision=%s shift_cells=%.3f response=%.3f seq=%s ts=%.3f",
                                revision,
                                drift.shift_cells,
                                drift.response,
                                seq,
                                ts,
                            )
                            reason = "board_moved"
                        else:
                            reason = "stale_geometry"
                        break
                    if drift_count:
                        continue
                    stable_count += 1
                    if stable_count >= max(3, monitor.consecutive_frames):
                        reason = None
                        break
            with self._lock:
                current = (
                    self._status["phase"] == "ready"
                    and self.current_lock is lock
                    and self._geometry_revision == revision
                    and self._drift_monitor is monitor
                )
            if not current and reason is None:
                reason = "stale_geometry"
            if reason is None and not self._is_ready(self.capture):
                reason = "camera_unavailable"
            if reason is None and time.monotonic() >= deadline:
                reason = "timeout"
        finally:
            if reason != "board_moved":
                if self._monitor_update_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                    try:
                        monitor.reset_streak()
                        if self._monitor_reset_pending is monitor:
                            self._monitor_reset_pending = None
                    finally:
                        self._monitor_update_lock.release()
                else:
                    self._monitor_reset_pending = monitor
            with self._lock:
                self._preflighting = False
        status = self.status()
        if reason is None and (status["phase"] != "ready" or status["geometry_revision"] != revision):
            reason = "stale_geometry"
        if reason is None and time.monotonic() >= deadline:
            reason = "timeout"
        return {"ready": reason is None, "reason": reason, "status": status}

    @_hardware_transaction
    def confirm_existing(self) -> dict:
        """Promote a persisted lock for this process after operator inspection."""
        with self._lock:
            if not self.allow_existing_reuse:
                raise ValueError("existing geometry reuse is disabled")
            if self._relocating:
                raise ValueError("relocation in progress")
            if self._preflighting:
                raise ValueError("preflight in progress")
            if self._status["phase"] not in self._REUSABLE_PHASES:
                raise ValueError(
                    "existing geometry can only be confirmed after restart, a failed run, or a cancelled run"
                )
            if self.current_lock is None:
                raise ValueError("no existing geometry to confirm")
            if self._status["lock_moved"]:
                # degraded → 重新标定 → 取消/失败 会把 phase 落到可沿用的三态里,但锁还是挪动前那把。
                raise ValueError("existing geometry no longer matches the moved board; relocate or recalibrate")
            if not self._is_ready(self.capture):
                raise ValueError("camera is not ready")
            lock = self.current_lock
            self._init_drift_monitor(lock)
            self._geometry_revision += 1
            self._status.update(
                phase="ready",
                session_calibrated=True,
                last_valid=True,
                trigger="operator_reuse",
                error=None,
                stopped_phase=None,
                metrics={},
                relocate_error=None,
            )
        self.on_success(lock)
        return self.status()

    @staticmethod
    def _is_ready(service) -> bool:
        value = getattr(service, "is_connected", False)
        return bool(value() if callable(value) else value)

    def _progress(self, phase: str, current: int, total: int) -> None:
        with self._lock:
            self._status["phase"] = phase
            self._status["progress"] = {"current": current, "total": total}
            self._status["pause_reason"] = None

    def _anchor_observed(self, row: int, col: int, point: tuple[float, float], color: str) -> None:
        with self._lock:
            self._detected_anchors.append(
                {
                    "row": int(row),
                    "col": int(col),
                    "x": float(point[0]),
                    "y": float(point[1]),
                    "color": color,
                }
            )

    def _lock_preconverged_exposure(self, request) -> None:
        handoff = getattr(self.capture, "lock_preconverged", None)
        if callable(handoff):
            handoff()
        else:
            request(auto_exposure=CAMERA_AUTO_EXPOSURE_OFF)

    def _converge_exposure(self, *, force_auto: bool = False, quad=None) -> None:
        """标定开始前把曝光收敛一次。无几何锁时,这是**唯一**会去动曝光的地方。

        根因(spec §2.1 + 终审 F1):CameraHub 在 open() 时关掉硬件 AE,而软件 AE 只在
        有几何锁的时候才跑 —— 无锁时 worker 的 `_warp_frame` 返回 `(None, False)`,
        `_run_ae` 那条线一次都进不去。「棋盘被挪了、请重新标定」之后正好是无锁态,
        于是曝光停在开机那一刻:白天标定必然停在曝光闸上,而产品内没有出路。

        只驱动硬件 AE,不去加大 exposure_absolute —— 后者实测无效(见上方常量注释)。

        **收敛完必须退回手动**,三条理由,第一条最硬:
        1. 锚点定位是一个**差分测量**(lit - dark),它必须在固定曝光下跑。硬件 AE 是连续
           作动的:整个锚点循环开着 AE,同一颗锚点的 dark 帧和 lit 帧就可能是在两个不同
           曝光下拍的,差分本身被污染 —— 而这是整条链上唯一的信号来源。这不是迁就系统
           别处的假定,是这个测量方法自己的要求。
        2. 标定末尾要拍空盘基线,而 GeometryLock.baseline 是曝光相关的,AE 一直开着会让它
           随光线漂,落子分类静默退化。
        3. camera.py 的 lock_exposure 与 worker `_run_ae` 都使用同一个原生手动模式值。

        2026-09-16 板上实测已确认交接会保留亮度：原生自动模式 3 收敛到 median=124，
        切原生手动模式 1 后连续三秒保持 median=125，且模式读回为 1。
        exposure_absolute 没有可靠实时回读，但 exposure_auto 模式本身必须通过
        CameraManager.controls_effective 校验；否则不能继续做 lit-dark 差分。

        有界:轮询不超过 EXPOSURE_CONVERGE_MAX_STEPS 次、总时长不超过
        EXPOSURE_CONVERGE_TIMEOUT_S 秒。超了就带着当前曝光往下走,不卡死也不失败 ——
        但**不静默**:那条路上日志是 warning,并带 `steps=N/MAX` 与 `outcome`,
        既说清「走了几步」也说清「从哪条路出去的」。
        """
        grab = getattr(self.capture, "grab_fresh", None)
        request = getattr(self.capture, "request_controls", None)
        if grab is None or request is None or self._cancel_event.is_set():
            return  # 没有运行时控制的相机(macOS 上 UVC 写入被静默拒绝):没什么可收敛的
        if force_auto:
            self._suppressed_exposure = None
            self._whole_suppression_exhausted = False
        metrics = self._measure_exposure_metrics(grab, quad=quad)
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled while measuring exposure")

        if not force_auto and self._suppressed_exposure is not None:
            if metrics is not None and needs_suppression(metrics):
                res = self._suppress_overexposure(grab, request, initial_metrics=metrics, quad=quad)
                if quad is None and not res.succeeded:
                    self._whole_suppression_exhausted = True
                return
            if metrics is not None and hard_gates_pass(metrics):
                try:
                    self._verify_manual_exposure_lock()
                except RuntimeError:
                    reapplied_metrics, verified_ok = self._apply_manual_exposure_step(
                        grab, request, self._suppressed_exposure, quad=quad
                    )
                    if verified_ok:
                        metrics = reapplied_metrics
                        if metrics is None:
                            self._suppressed_exposure = None
                        elif needs_suppression(metrics):
                            res = self._suppress_overexposure(grab, request, initial_metrics=metrics, quad=quad)
                            if quad is None and not res.succeeded:
                                self._whole_suppression_exhausted = True
                            return
                        elif not hard_gates_pass(metrics):
                            self._suppressed_exposure = None
                    else:
                        self._suppressed_exposure = None
                        _, recovered_ok, _ = self._recover_clean_manual_controls(grab, request, None, quad=quad)
                        if not recovered_ok:
                            raise RuntimeError("manual exposure lock readback failed")
                if self._suppressed_exposure is not None and metrics is not None and hard_gates_pass(metrics):
                    logger.info(
                        "geometry exposure keep-suppressed: exposure=%.1f median=%.0f clip=%.3f "
                        "board_median=%s board_clip=%s",
                        self._suppressed_exposure,
                        metrics.whole_median,
                        metrics.whole_clip_frac,
                        None if metrics.board_median is None else round(metrics.board_median),
                        None if metrics.board_clip_frac is None else f"{metrics.board_clip_frac:.3f}",
                    )
                    return
            else:
                self._suppressed_exposure = None

        if metrics is None or (self._metrics_in_band(metrics) and not force_auto):
            # 亮度合格不代表曝光已经锁住。标定的 lit-dark 差分要求两帧使用同一曝光，
            # 所以这条短路也必须切到手动并验证驱动读回，而不是直接进入锚点循环。
            self._lock_preconverged_exposure(request)
            requested_after = time.monotonic()
            settled = self._wait_for_manual_exposure_readback(grab, requested_after=requested_after)
            logger.info(
                "geometry exposure lock: median %s -> manual verified, median now %s",
                None if metrics is None else round(metrics.whole_median),
                None if settled is None else round(settled["median"]),
            )
            self._suppress_settled_if_needed(grab, request, settled, quad=quad)
            return
        logger.info(
            "geometry exposure converge: start median=%.0f clip=%.3f -> hardware AE",
            metrics.whole_median,
            metrics.whole_clip_frac,
        )
        request(auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
        deadline = time.monotonic() + self.EXPOSURE_CONVERGE_TIMEOUT_S
        # 初值 = 「一路没 break,把步数用完了」。每条退出路径各自改写它,
        # 这样日志里那个 outcome 说的就是**真的从哪条路出去的**,不是推出来的。
        outcome = "max_steps"
        steps = 0
        last_stats = {"median": metrics.whole_median, "clip_frac": metrics.whole_clip_frac}
        try:
            for _step in range(self.EXPOSURE_CONVERGE_MAX_STEPS):
                if self._cancel_event.wait(self.EXPOSURE_CONVERGE_POLL_S):
                    outcome = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    outcome = "timeout"
                    break
                steps += 1
                step_metrics = self._measure_exposure_metrics(grab, quad=quad)
                if self._cancel_event.is_set():
                    raise CalibrationCancelled("calibration cancelled while measuring exposure")
                if step_metrics is None:
                    last_stats = None
                    outcome = "no_frame"
                    break
                last_stats = {"median": step_metrics.whole_median, "clip_frac": step_metrics.whole_clip_frac}
                if self._metrics_in_band(step_metrics):
                    outcome = "converged"
                    break
        finally:
            # 关回手动必须**无条件**发生。cancelled/timeout/no_frame/max_steps 四条都是
            # break,本来就走得到这里;唯一漏掉的是**抛异常**那条 —— 而它的代价最贵:
            # AE 被留在开着的状态会跨到**下一次**标定,让每一颗锚点的 dark 帧和 lit 帧
            # 落在两个不同曝光上,污染差分这个唯一的信号来源。本次失败是响的
            # (phase=failed),下一次测错是哑的。
            # 只把关闭动作放进来,**不吞异常**:异常照旧往上抛,由 _run 的 except 变成
            # phase=failed。日志那几行故意留在 finally 外面 —— 它们要再取一帧,在异常
            # 传播途中取帧再抛就会用新异常盖掉真正的那个。
            self._lock_preconverged_exposure(request)
            requested_after = time.monotonic()
        settled = self._wait_for_manual_exposure_readback(grab, requested_after=requested_after)
        # 一行里四件事,每件都在回答一个自己回答不了的问题:
        #  - 交接前后两个 median:两个数接近 ⇒ 驱动保留了 AE 收敛值;后一个跳回高位
        #    ⇒ 「驱动把曝光弹回 default」的指纹。否则 journal 里只有一个
        #    frame_overexposed,分不清是屋里太亮还是这次收敛白做了。
        #  - steps=N/MAX 与 outcome:上限现在是板上实测的 20 秒(见常量注释),但那条实测
        #    只量了「暗→亮」方向,生产是「过曝→带内」。这两个数一打出来,跑一次白天的
        #    标定就知道 20 秒对不对 —— 生产方向的收敛时间只能这么拿到。
        # 撞上限/超时退出时,标定是**带着没收敛完的曝光继续往下跑**的 —— 这条路不该
        # 静默,所以它是 warning 而不是 info。收敛/取消/没帧都不算(前者成功,后两者
        # 上游自己会报)。
        capped = outcome in {"max_steps", "timeout"}
        emit = logger.warning if capped else logger.info
        emit(
            "geometry exposure converge: median %s -> manual, median now %s "
            "(in_band=%s steps=%d/%d outcome=%s capped=%s)",
            None if last_stats is None else round(last_stats["median"]),
            None if settled is None else round(settled["median"]),
            None if settled is None else self._in_target_band(settled),
            steps,
            self.EXPOSURE_CONVERGE_MAX_STEPS,
            outcome,
            capped,
        )
        self._suppress_settled_if_needed(grab, request, settled, quad=quad)

    def _suppress_settled_if_needed(self, grab, request, settled: dict | None, *, quad=None) -> None:
        if settled is None:
            return
        settled_metrics = (
            ExposureMetrics(settled["median"], settled["clip_frac"])
            if quad is None
            else self._measure_exposure_metrics(grab, quad=quad)
        )
        if settled_metrics is not None and needs_suppression(settled_metrics):
            res = self._suppress_overexposure(grab, request, initial_metrics=settled_metrics, quad=quad)
            if quad is None and not res.succeeded:
                self._whole_suppression_exhausted = True

    def _manual_controls_verified(self) -> bool:
        mode = self._finite_control_readback(getattr(self.capture, "current_auto_exposure", None))
        return bool(
            getattr(self.capture, "controls_effective", None) is True
            and mode is not None
            and _auto_exposure_readback_matches(CAMERA_AUTO_EXPOSURE_MANUAL, mode)
        )

    def _verify_manual_exposure_lock(self) -> None:
        if not self._manual_controls_verified():
            raise RuntimeError("manual exposure lock readback failed")

    def _wait_for_manual_exposure_readback(self, grab, *, requested_after: float) -> dict | None:
        settled, completed = self._wait_for_exposure_controls(grab, cancellable=True)
        if not completed:
            raise RuntimeError("manual exposure lock readback failed")
        try:
            self._verify_manual_exposure_lock()
        except RuntimeError:
            # A final driver failure is still the error. Only independent evidence
            # from three fresh frames can additionally explain severe illumination.
            if getattr(self.capture, "controls_effective", None) is not None and self._is_ready(self.capture):
                try:
                    probed = probe_frame_exposure(
                        self.capture, after_ts=requested_after, cancel_event=self._cancel_event
                    )
                except Exception as exc:
                    logger.warning("geometry exposure failure probe failed: %s", exc)
                    probed = None
                if self._cancel_event.is_set():
                    raise CalibrationCancelled("calibration cancelled during exposure diagnosis")
                if probed is not None:
                    ok, reason, stats = probed
                    if not ok:
                        with self._lock:
                            self._status["metrics"]["exposure"] = {**stats, "reason": reason, "confirmed": True}
            raise
        return settled

    def _wait_for_exposure_controls(self, grab, *, cancellable: bool) -> tuple[dict | None, bool]:
        deadline = time.monotonic() + self.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S
        settled = None
        while time.monotonic() < deadline:
            if cancellable and self._cancel_event.is_set():
                raise CalibrationCancelled("calibration cancelled while waiting for exposure controls")
            settled = self._measure_exposure(grab)
            if cancellable and self._cancel_event.is_set():
                raise CalibrationCancelled("calibration cancelled while waiting for exposure controls")
            if time.monotonic() >= deadline:
                break
            if getattr(self.capture, "controls_effective", None) is not None:
                return settled, True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = min(self.EXPOSURE_CONTROL_VERIFY_POLL_S, remaining)
            if cancellable:
                self._cancel_event.wait(delay)
            else:
                # Rollback must complete even when the operator cancelled the run.
                time.sleep(delay)
        if cancellable and self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled while waiting for exposure controls")
        return settled, False

    @staticmethod
    def _grab_frame(grab, *, after_ts: float | None = None, settle_ms: float = 0.0):
        if after_ts is not None:
            try:
                return grab(after_ts=after_ts, settle_ms=settle_ms)
            except TypeError:
                return grab(settle_ms=settle_ms)
        return grab(settle_ms=settle_ms)

    @staticmethod
    def _metrics_from_frame(frame, *, quad=None) -> ExposureMetrics:
        whole = check_frame_exposure(frame)[2]
        if quad is not None:
            board = check_grid_lighting(frame, quad)[1]
            return ExposureMetrics(
                whole_median=whole["median"],
                whole_clip_frac=whole["clip_frac"],
                board_median=board["board_median"],
                board_clip_frac=board["board_clip_frac"],
            )
        return ExposureMetrics(whole_median=whole["median"], whole_clip_frac=whole["clip_frac"])

    def _measure_exposure_metrics(
        self, grab, *, quad=None, after_ts: float | None = None, settle_ms: float = 0.0
    ) -> ExposureMetrics | None:
        frame, _seq, _ts = self._grab_frame(grab, after_ts=after_ts, settle_ms=settle_ms)
        if frame is None:
            return None
        return self._metrics_from_frame(frame, quad=quad)

    @staticmethod
    def _measure_exposure(grab) -> dict | None:
        """整帧统计复用曝光闸那一套(check_frame_exposure),不另起炉灶。"""
        frame, _seq, _ts = grab(settle_ms=0.0)
        if frame is None:
            return None
        return check_frame_exposure(frame)[2]

    def _in_target_band(self, stats: dict) -> bool:
        return (
            self.EXPOSURE_TARGET_LO <= stats["median"] <= self.EXPOSURE_TARGET_HI
            and stats["clip_frac"] < self.EXPOSURE_CLIP_TARGET_MAX
        )

    def _metrics_in_band(self, metrics: ExposureMetrics) -> bool:
        if metrics.board_median is not None:
            return is_in_convergence_band(metrics)
        return self._in_target_band({"median": metrics.whole_median, "clip_frac": metrics.whole_clip_frac})

    def _apply_manual_exposure_step(
        self, grab, request, exposure: float, *, quad=None
    ) -> tuple[ExposureMetrics | None, bool]:
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled before applying manual exposure")
        req_ts = time.monotonic()
        request(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL, exposure=float(exposure))
        frame, _seq, _ts = self._grab_frame(grab, after_ts=req_ts, settle_ms=self.EXPOSURE_SUPPRESS_SETTLE_MS)
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled while applying manual exposure")
        if getattr(self.capture, "controls_effective", None) is None:
            deadline = req_ts + min(self.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S, 3.0)
            while getattr(self.capture, "controls_effective", None) is None and time.monotonic() < deadline:
                if self._cancel_event.is_set():
                    raise CalibrationCancelled("calibration cancelled while verifying manual exposure")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if self._cancel_event.wait(min(self.EXPOSURE_CONTROL_VERIFY_POLL_S, remaining)):
                    raise CalibrationCancelled("calibration cancelled while verifying manual exposure")
            if self._cancel_event.is_set():
                raise CalibrationCancelled("calibration cancelled while verifying manual exposure")
            if getattr(self.capture, "controls_effective", None) is True:
                frame, _seq, _ts = self._grab_frame(
                    grab, after_ts=time.monotonic(), settle_ms=self.EXPOSURE_SUPPRESS_SETTLE_MS
                )
                if self._cancel_event.is_set():
                    raise CalibrationCancelled("calibration cancelled after manual exposure settled")
        verified_ok = self._manual_controls_verified()
        return (self._metrics_from_frame(frame, quad=quad) if frame is not None else None, verified_ok)

    def _recover_clean_manual_controls(
        self, grab, request, fallback_exposure: float | None, *, quad=None
    ) -> tuple[ExposureMetrics | None, bool, float | None]:
        if fallback_exposure is not None:
            metrics, verified_ok = self._apply_manual_exposure_step(grab, request, fallback_exposure, quad=quad)
            if verified_ok:
                return metrics, True, fallback_exposure
        self._lock_preconverged_exposure(request)
        _settled, completed = self._wait_for_exposure_controls(grab, cancellable=True)
        ok = bool(completed and self._manual_controls_verified())
        return None, ok, None

    def _abort_rejected_suppression_step(
        self,
        grab,
        request,
        *,
        rejected_exposure: float,
        fallback_exposure: float | None,
        steps: int,
        initial_metrics: ExposureMetrics,
        last_metrics: ExposureMetrics | None,
        quad=None,
    ) -> SuppressionResult:
        restored_metrics, recovered_ok, restored_exp = self._recover_clean_manual_controls(
            grab, request, fallback_exposure, quad=quad
        )
        if not recovered_ok:
            self._suppressed_exposure = None
            raise RuntimeError("manual exposure lock readback failed")
        self._suppressed_exposure = (
            restored_exp
            if (restored_exp is not None and restored_metrics is not None and hard_gates_pass(restored_metrics))
            else None
        )
        logger.warning(
            "geometry exposure suppress aborted: step exposure=%.1f rejected; restored=%s",
            rejected_exposure,
            restored_exp,
        )
        return SuppressionResult(
            False,
            "controls_rejected",
            restored_exp,
            steps,
            initial_metrics,
            restored_metrics or last_metrics,
        )

    def _suppress_overexposure(
        self, grab, request, *, initial_metrics: ExposureMetrics, quad=None
    ) -> SuppressionResult:
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled before exposure suppression")
        if not needs_suppression(initial_metrics):
            ok = hard_gates_pass(initial_metrics)
            return SuppressionResult(
                ok,
                "already_ok" if ok else "not_overexposed",
                self._suppressed_exposure,
                0,
                initial_metrics,
                initial_metrics,
            )

        planner = ExposureSuppressionPlanner()
        deadline = time.monotonic() + self.EXPOSURE_SUPPRESS_TIMEOUT_S
        steps = 0
        current_applied = self._suppressed_exposure
        last_verified = self._suppressed_exposure
        last_over_verified: float | None = None
        last_metrics: ExposureMetrics | None = None
        reason = "exhausted"

        while True:
            if self._cancel_event.is_set():
                raise CalibrationCancelled("calibration cancelled during exposure suppression")
            candidate = planner.next_exposure()
            if candidate is None:
                break
            if time.monotonic() >= deadline:
                reason = "timeout"
                break
            steps += 1
            metrics, verified_ok = self._apply_manual_exposure_step(grab, request, candidate, quad=quad)
            if not verified_ok:
                fallback = (
                    planner.best_exposure
                    if (planner.best_exposure is not None and planner.best_exposure != candidate)
                    else (last_verified if last_verified != candidate else None)
                )
                return self._abort_rejected_suppression_step(
                    grab,
                    request,
                    rejected_exposure=candidate,
                    fallback_exposure=fallback,
                    steps=steps,
                    initial_metrics=initial_metrics,
                    last_metrics=last_metrics,
                    quad=quad,
                )
            current_applied = candidate
            last_verified = candidate
            if metrics is None:
                reason = "no_frames"
                break
            last_metrics = metrics
            if classify_suppression_metrics(metrics) == "over":
                last_over_verified = candidate
            status = planner.observe(candidate, metrics)
            if status in ("accepted", "exhausted"):
                break

        if planner.best_exposure is not None:
            target_best = planner.best_exposure
            if current_applied != target_best:
                final_metrics, final_ok = self._apply_manual_exposure_step(grab, request, target_best, quad=quad)
                if not final_ok:
                    fallback = last_verified if last_verified != target_best else None
                    return self._abort_rejected_suppression_step(
                        grab,
                        request,
                        rejected_exposure=target_best,
                        fallback_exposure=fallback,
                        steps=steps,
                        initial_metrics=initial_metrics,
                        last_metrics=last_metrics,
                        quad=quad,
                    )
            else:
                final_metrics = last_metrics
            valid = final_metrics is not None and hard_gates_pass(final_metrics)
            applied = target_best if valid else None
            self._suppressed_exposure = applied
            final_reason = (
                "accepted"
                if planner.accepted and valid
                else ("best_valid" if valid else ("no_frames" if final_metrics is None else reason))
            )
        else:
            if (
                last_metrics is not None
                and classify_suppression_metrics(last_metrics) == "under"
                and last_over_verified is not None
                and current_applied != last_over_verified
            ):
                restored_metrics, ok = self._apply_manual_exposure_step(grab, request, last_over_verified, quad=quad)
                if not ok:
                    return self._abort_rejected_suppression_step(
                        grab,
                        request,
                        rejected_exposure=last_over_verified,
                        fallback_exposure=None,
                        steps=steps,
                        initial_metrics=initial_metrics,
                        last_metrics=last_metrics,
                        quad=quad,
                    )
                last_metrics = restored_metrics or last_metrics
            self._suppressed_exposure = None
            valid = False
            final_metrics = last_metrics
            final_reason = reason
            applied = None

        emit = logger.info if valid else logger.warning
        emit(
            "geometry exposure suppress: quad=%s start=(%.0f,%.3f,%s,%s) -> exposure=%s final=(%s,%s,%s,%s) "
            "(ok=%s steps=%d reason=%s)",
            quad is not None,
            initial_metrics.whole_median,
            initial_metrics.whole_clip_frac,
            None if initial_metrics.board_median is None else round(initial_metrics.board_median),
            None if initial_metrics.board_clip_frac is None else f"{initial_metrics.board_clip_frac:.3f}",
            None if applied is None else f"{applied:.1f}",
            None if final_metrics is None else round(final_metrics.whole_median),
            None if final_metrics is None else f"{final_metrics.whole_clip_frac:.3f}",
            (
                None
                if (final_metrics is None or final_metrics.board_median is None)
                else round(final_metrics.board_median)
            ),
            (
                None
                if (final_metrics is None or final_metrics.board_clip_frac is None)
                else f"{final_metrics.board_clip_frac:.3f}"
            ),
            valid,
            steps,
            final_reason,
        )
        return SuppressionResult(valid, final_reason, applied, steps, initial_metrics, final_metrics)

    @staticmethod
    def _finite_control_readback(value) -> float | None:
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        return value if np.isfinite(value) else None

    def _snapshot_exposure_controls(self) -> float | None:
        # CAP_PROP_EXPOSURE is intentionally absent.  On the RK3562 UVC driver its
        # readback can stay at a stale shadow value (for example 5000) after AE has
        # converged; writing that value back on rollback makes the next frame black.
        return self._finite_control_readback(getattr(self.capture, "current_auto_exposure", None))

    def _restore_exposure_controls(self, auto_exposure: float | None) -> None:
        request = getattr(self.capture, "request_controls", None)
        if request is None:
            return
        if auto_exposure is not None and _auto_exposure_readback_matches(CAMERA_AUTO_EXPOSURE_MANUAL, auto_exposure):
            target_auto_exposure = CAMERA_AUTO_EXPOSURE_MANUAL
            request(auto_exposure=target_auto_exposure)
        elif auto_exposure is not None and _auto_exposure_readback_matches(CAMERA_AUTO_EXPOSURE_ON, auto_exposure):
            target_auto_exposure = CAMERA_AUTO_EXPOSURE_ON
            request(auto_exposure=target_auto_exposure)
        else:
            return

        grab = getattr(self.capture, "grab_fresh", None)
        completed = True
        if grab is not None:
            _settled, completed = self._wait_for_exposure_controls(grab, cancellable=False)
        effective = getattr(self.capture, "controls_effective", None)
        current_auto_exposure = self._finite_control_readback(getattr(self.capture, "current_auto_exposure", None))
        restored = (
            completed
            and effective is True
            and current_auto_exposure is not None
            and _auto_exposure_readback_matches(target_auto_exposure, current_auto_exposure)
        )
        if not restored:
            logger.warning(
                "geometry exposure restore readback failed: controls_effective=%r target_auto=%r current_auto=%r",
                effective,
                target_auto_exposure,
                current_auto_exposure,
            )

    def _cancel_if_requested(self) -> bool:
        if not self._cancel_event.is_set():
            return False
        with self._lock:
            self._status["stopped_phase"] = self._status["phase"]
            self._status["phase"] = "cancelled"
        return True

    def _before_publish(self) -> None:
        """Linearize cancellation immediately before the durable pointer/file swap."""
        with self._lock:
            if self._cancel_event.is_set():
                raise CalibrationCancelled("calibration cancelled before publication")
            self._publish_started = True

    def _persist_legacy(self, lock) -> None:
        """Stage both legacy files before crossing the publication boundary."""
        self.save_path.parent.mkdir(parents=True, exist_ok=True)
        staging_path = Path(tempfile.mkdtemp(prefix=f".{self.save_path.name}.", dir=self.save_path.parent))
        try:
            staged_path = staging_path / self.save_path.name
            staged_sidecar = staged_path.with_suffix(".json")
            final_sidecar = self.save_path.with_suffix(".json")
            backup_path = staging_path / "previous.npz"
            backup_sidecar = staging_path / "previous.json"
            save_geometry_lock(lock, staged_path)
            previous_files = (
                (self.save_path, backup_path, self.save_path.exists()),
                (final_sidecar, backup_sidecar, final_sidecar.exists()),
            )
            for final_path, backup, existed in previous_files:
                if existed:
                    shutil.copyfile(final_path, backup)
            self._before_publish()
            try:
                os.replace(staged_path, self.save_path)
                os.replace(staged_sidecar, final_sidecar)
            except Exception as publish_exc:
                rollback_errors = []
                for final_path, backup, existed in previous_files:
                    try:
                        if existed:
                            os.replace(backup, final_path)
                        else:
                            final_path.unlink(missing_ok=True)
                    except Exception as rollback_exc:
                        rollback_errors.append(f"{final_path.name}: {rollback_exc}")
                if rollback_errors:
                    detail = "; ".join(rollback_errors)
                    raise LegacyPublishRollbackError(
                        f"legacy geometry publish failed ({publish_exc}); rollback failed ({detail}); "
                        "persisted geometry state is unknown"
                    ) from publish_exc
                raise
        finally:
            try:
                shutil.rmtree(staging_path)
            except Exception as cleanup_exc:
                # Publication/rollback has already reached its definitive outcome;
                # staging cleanup must not make callers infer the opposite state.
                logger.warning("legacy geometry staging cleanup failed at %s: %s", staging_path, cleanup_exc)

    def _grab_stability_frame(self, gate: CalibrationStabilityGate, *, after_ts: float, settle_ms: float):
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled before stability capture")
        cutoff = max(after_ts, self._stability_last_ts)
        frame, seq, ts = self.capture.grab_fresh(after_ts=cutoff, settle_ms=settle_ms)
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled during stability capture")
        if (
            frame is None
            or not isinstance(seq, (int, np.integer))
            or isinstance(seq, (bool, np.bool_))
            or seq <= self._stability_last_seq
            or not isinstance(ts, (int, float, np.integer, np.floating))
            or not np.isfinite(ts)
            or ts <= cutoff + settle_ms / 1000.0
        ):
            gate.reset()
            raise RuntimeError("no_frames")
        self._stability_last_seq, self._stability_last_ts = seq, ts
        return frame

    def _wait_lighting(self, reason: str, gate: CalibrationStabilityGate, *, allow_auto_suppress: bool = False) -> None:
        gate.reset()
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled before lighting recheck")
        cleared = self.led.clear(strict=True)
        if not cleared.get("ok"):
            raise RuntimeError("led_clear_failed")
        if (
            allow_auto_suppress
            and reason == "frame_overexposed"
            and callable(getattr(self.capture, "request_controls", None))
            and callable(getattr(self.capture, "grab_fresh", None))
        ):
            frame = self._grab_stability_frame(
                gate,
                after_ts=max(time.monotonic(), cleared["shown_at"]),
                settle_ms=0.0,
            )
            gate.observe(frame)
            quad = gate.quad if gate.grid_visible else None
            metrics = self._metrics_from_frame(frame, quad=quad)
            ran_suppress = False
            res = None
            if needs_suppression(metrics):
                ran_suppress = True
                res = self._suppress_overexposure(
                    self.capture.grab_fresh,
                    self.capture.request_controls,
                    initial_metrics=metrics,
                    quad=quad,
                )
                if quad is None and not res.succeeded:
                    self._whole_suppression_exhausted = True
                if res.reason == "no_frames":
                    raise RuntimeError("no_frames")
            if not ran_suppress or res.succeeded:
                verify = self._grab_stability_frame(
                    gate,
                    after_ts=max(time.monotonic(), self._stability_last_ts),
                    settle_ms=0.0,
                )
                whole_ok, whole_reason, _ = check_frame_exposure(verify)
                gate.observe(verify)
                issue, _stats = check_grid_lighting(verify, gate.quad) if gate.grid_visible else (None, {})
                if whole_ok and gate.grid_visible and issue is None:
                    logger.info(
                        "geometry lighting auto-recovered via suppression (ran=%s exposure=%s)",
                        ran_suppress,
                        None if res is None else res.applied_exposure,
                    )
                    gate.reset()
                    return
                reason = (whole_reason if not whole_ok else issue) or reason
            gate.reset()
        while not self._cancel_event.is_set():
            with self._lock:
                self._status["phase"] = "lighting_paused"
                self._status["pause_reason"] = reason
            self._lighting_recheck.wait(0.2)
            if not self._lighting_recheck.is_set() or self._cancel_event.is_set():
                continue
            self._lighting_recheck.clear()
            self._converge_exposure(force_auto=True, quad=gate.quad if gate.grid_visible else None)
            gate.reset()
            frame = self._grab_stability_frame(
                gate,
                after_ts=max(time.monotonic(), cleared["shown_at"]),
                settle_ms=0.0,
            )
            whole_ok, whole_reason, _ = check_frame_exposure(frame)
            if not whole_ok:
                reason = whole_reason
                continue
            _visible, grid_reason = gate.observe(frame)
            issue, _stats = check_grid_lighting(frame, gate.quad) if gate.grid_visible else (None, {})
            reason = issue
            if reason is None:
                gate.reset()  # exposure changes require a complete new stable sequence
                return
        raise CalibrationCancelled("calibration cancelled during lighting recheck")

    def _wait_stable(
        self,
        gate: CalibrationStabilityGate,
        resume_phase: str,
        current: int,
        *,
        reset: bool = True,
    ) -> None:
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled before stability wait")
        cleared = self.led.clear(strict=True)
        if not cleared.get("ok"):
            gate.reset()
            raise RuntimeError("led_clear_failed")
        if reset:
            gate.reset()
        last_logged = 0.0
        cutoff = max(time.monotonic(), cleared["shown_at"])
        tried_whole = self._whole_suppression_exhausted
        tried_board = False
        while not self._cancel_event.is_set():
            frame = self._grab_stability_frame(gate, after_ts=cutoff, settle_ms=120.0)
            cutoff = self._stability_last_ts
            whole_ok, whole_reason, _ = check_frame_exposure(frame)
            if not whole_ok:
                if (
                    whole_reason == "frame_overexposed"
                    and not tried_whole
                    and callable(getattr(self.capture, "request_controls", None))
                ):
                    tried_whole = True
                    res = self._suppress_overexposure(
                        self.capture.grab_fresh,
                        self.capture.request_controls,
                        initial_metrics=self._metrics_from_frame(frame),
                    )
                    if res.reason == "no_frames":
                        raise RuntimeError("no_frames")
                    if res.succeeded:
                        gate.reset()
                        cutoff = max(cutoff, self._stability_last_ts, time.monotonic())
                        continue
                    self._whole_suppression_exhausted = True
                self._wait_lighting(whole_reason, gate)
                gate.reset()
                tried_whole = self._whole_suppression_exhausted
                tried_board = False
                cutoff = max(cutoff, self._stability_last_ts, time.monotonic())
                continue
            ready, reason = gate.observe(frame)
            with self._lock:
                self._status["grid_warning"] = None if gate.grid_visible else "grid_not_visible"
            if not ready:
                now = time.monotonic()
                if now - last_logged >= 2.0:
                    logger.info(
                        "geometry stability wait phase=%s point=%d reason=%s stable=%d motion=%s",
                        resume_phase,
                        current,
                        reason,
                        gate.stable_frames,
                        gate.last_motion_ratios,
                    )
                    last_logged = now
                with self._lock:
                    self._status["phase"] = "obstructed" if reason == "board_occluded" else "waiting_stable"
                    self._status["pause_reason"] = reason
                continue
            issue, _stats = check_grid_lighting(frame, gate.quad) if gate.grid_visible else (None, {})
            if issue is not None:
                if (
                    issue == "frame_overexposed"
                    and not tried_board
                    and callable(getattr(self.capture, "request_controls", None))
                ):
                    tried_board = True
                    res = self._suppress_overexposure(
                        self.capture.grab_fresh,
                        self.capture.request_controls,
                        initial_metrics=self._metrics_from_frame(frame, quad=gate.quad),
                        quad=gate.quad,
                    )
                    if res.reason == "no_frames":
                        raise RuntimeError("no_frames")
                    if res.succeeded:
                        gate.reset()
                        cutoff = max(cutoff, self._stability_last_ts, time.monotonic())
                        continue
                self._wait_lighting(issue, gate)
                gate.reset()
                tried_whole = self._whole_suppression_exhausted
                tried_board = False
                cutoff = max(cutoff, self._stability_last_ts, time.monotonic())
                continue
            if gate.anchors_displaced():
                # A stable new position cannot share LED points fitted at the old position.
                with self._lock:
                    self._status["phase"] = resume_phase
                raise CalibrationBoardMoved("board_moved")
            self._progress(resume_phase, current, 5)
            logger.info(
                "geometry stability ready phase=%s point=%d motion=%s", resume_phase, current, gate.last_motion_ratios
            )
            return
        raise CalibrationCancelled("calibration cancelled during stability wait")

    def _guard_live_frame(self, gate: CalibrationStabilityGate, frame, dark: bool) -> None:
        if self._cancel_event.is_set():
            raise CalibrationCancelled("calibration cancelled before capture guard")
        whole_ok, whole_reason, _ = check_frame_exposure(frame)
        if not whole_ok:
            gate.reset()
            raise LightingInterrupted(whole_reason)
        reason = gate.capture_reason(frame)
        with self._lock:
            self._status["grid_warning"] = None if gate.grid_visible else "grid_not_visible"
        if reason == "board_moved":
            raise CalibrationBoardMoved("board_moved")
        if reason is not None:
            logger.info(
                "geometry capture interrupted phase=%s point=%d reason=%s dark=%s",
                self._status["phase"],
                self._status["progress"]["current"],
                reason,
                dark,
            )
            gate.reset()
            with self._lock:
                self._status["phase"] = "obstructed" if reason == "board_occluded" else "waiting_stable"
                self._status["pause_reason"] = reason
            raise CalibrationInterrupted(reason)
        # Assess lighting on dark frames. The LED is intentionally absent from this sample.
        if dark and gate.grid_visible:
            issue, _stats = check_grid_lighting(frame, gate.quad)
            if issue is not None:
                gate.reset()
                raise LightingInterrupted(issue)

    def _run(self) -> None:
        self._suppressed_exposure = None
        self._whole_suppression_exhausted = False
        exposure_snapshot = self._snapshot_exposure_controls()
        committed = False
        try:
            # Free the CPU the vision worker hogs for the whole run; on_resume (finally)
            # re-arms it on the new lock (success) or the previous one (failure/cancel).
            self.on_suspend()
            # Exposure can be too dark for the grid to be visible at all. Brighten
            # first without flashing, then require a clear, stable grid before LED.
            gate = None

            def observe_anchor(row, col, point, color):
                self._anchor_observed(row, col, point, color)
                if gate is not None:
                    gate.confirm_anchor(row, col, point)

            def confirm_batch_reference(before, after):
                reason = gate.prepare_batch_confirmation(before, after)
                if reason == "board_moved":
                    raise CalibrationBoardMoved(reason)
                if reason is not None:
                    raise CalibrationInterrupted(reason)

            def reset_batch_reference():
                nonlocal gate
                # The rejected batch has no confirmed anchors. Reacquire a
                # stable grid without reusing its motion or corner history.
                gate = CalibrationStabilityGate()

            calibrator = self.calibrator_factory(
                led=self.led,
                capture=self.capture,
                cancel_event=self._cancel_event,
                progress=self._progress,
                anchor_observer=observe_anchor,
            )
            if hasattr(calibrator, "configure_live"):
                gate = CalibrationStabilityGate()
                self._stability_last_seq, self._stability_last_ts = -1, 0.0
                calibrator.configure_live(
                    before_capture=lambda phase, current, _total: self._wait_stable(gate, phase, current, reset=False),
                    frame_guard=lambda frame, dark: self._guard_live_frame(gate, frame, dark),
                    anchor_roi=lambda row, col: gate.anchor_roi(row, col),
                    on_lighting=lambda reason: self._wait_lighting(reason, gate, allow_auto_suppress=True),
                )
                if hasattr(calibrator, "configure_batch"):
                    calibrator.configure_batch(
                        confirm_reference=confirm_batch_reference,
                        reset_reference=reset_batch_reference,
                    )
            self._progress("converging_exposure", 0, 5)
            self._converge_exposure()
            if hasattr(calibrator, "configure_live"):
                self._wait_stable(gate, "dark_reference", 0)
                if self._cancel_if_requested():
                    return
                # A hand could have biased the first AE pass; meter once more on
                # the now-visible empty board, then discard the exposure transition.
                self._progress("converging_exposure", 0, 5)
                self._converge_exposure(quad=gate.quad if gate is not None and gate.grid_visible else None)
                self._wait_stable(gate, "dark_reference", 0)
            if self._cancel_if_requested():
                return
            result = calibrator.calibrate()
            if self._cancel_if_requested():
                return
            if result.reason == "cancelled":
                with self._lock:
                    self._status["stopped_phase"] = self._status["phase"]
                    self._status["phase"] = "cancelled"
                return
            if not result.ok or result.lock is None:
                with self._lock:
                    self._status["stopped_phase"] = self._status["phase"]
                    self._status["phase"] = "failed"
                    self._status["error"] = result.reason or "calibration_failed"
                    # 失败诊断是这一层唯一的可观测出口 —— 丢掉它,任何人都分不清
                    # low_signal / ambiguous_blobs / show_failed(见 spec §2.3)。
                    metrics = {"attempts": [dict(a) for a in result.attempts]}
                    # 曝光闸的统计走自己的键:它不是一次闪灯尝试,混进 attempts 会让
                    # 界面把「闸在门口拒绝了」讲成「找了 13 个位置一个都没找到」。
                    if result.exposure_stats is not None:
                        metrics["exposure"] = dict(result.exposure_stats)
                    self._status["metrics"] = metrics
                return

            drift_monitor = self._prepare_drift_monitor(result.lock)
            fit = result.fit
            metrics = {
                "inlier_count": getattr(fit, "inlier_count", None),
                "rms_residual": getattr(fit, "rms_residual", None),
                "max_residual": getattr(fit, "max_residual", None),
            }
            if self._cancel_if_requested():
                return
            if self.persist_state is None:
                self._persist_legacy(result.lock)
            else:
                auto_exposure = self._finite_control_readback(getattr(self.capture, "current_auto_exposure", None))
                if (
                    getattr(self.capture, "controls_effective", None) is not True
                    or auto_exposure is None
                    or not _auto_exposure_readback_matches(CAMERA_AUTO_EXPOSURE_MANUAL, auto_exposure)
                ):
                    raise RuntimeError("camera is not in verified manual exposure mode after calibration")
                # Persist the replay-safe procedure, never the driver's unreliable
                # CAP_PROP_EXPOSURE shadow readback.
                self.persist_state(
                    result.lock,
                    CAMERA_STRATEGY_HARDWARE_AUTO_THEN_LOCK,
                    self._before_publish,
                )
            committed = True
            with self._lock:
                self.current_lock = result.lock
                self._drift_monitor = drift_monitor
                self._geometry_revision += 1
                self._full_calibration_completed = True
                self._status.update(
                    phase="ready",
                    progress={"current": 5, "total": 5},
                    pause_reason=None,
                    grid_warning=None,
                    session_calibrated=True,
                    last_valid=True,
                    error=None,
                    stopped_phase=None,
                    metrics=metrics,
                    relocate_error=None,
                    lock_moved=False,
                )
            try:
                self.on_success(result.lock)
            except Exception as exc:
                logger.warning("geometry calibration on_success failed after commit: %s", exc)
            seed_scores = [
                float(a["score"]) for a in result.attempts if a.get("ok") and float(a.get("score") or 0.0) > 0.0
            ]
            if seed_scores and self.on_guidance_seeded is not None:
                try:
                    self.on_guidance_seeded(
                        float(np.median(seed_scores)), float(getattr(self.led, "guidance_scale", 1.0))
                    )
                except Exception as exc:
                    logger.warning("on_guidance_seeded failed after commit: %s", exc)
        except CalibrationCancelled:
            with self._lock:
                self._status["stopped_phase"] = self._status["phase"]
                self._status["phase"] = "cancelled"
        except CalibrationBoardMoved:
            with self._lock:
                self._status["stopped_phase"] = self._status["phase"]
                self._status.update(
                    phase="failed",
                    error="board_moved",
                    session_calibrated=False,
                    lock_moved=True,
                )
            # Invalidate the old runtime warp before on_resume can re-arm the worker.
            try:
                self.on_degraded()
            except Exception as invalidate_exc:
                logger.error("runtime geometry invalidation failed after board movement: %s", invalidate_exc)
        except LegacyPublishRollbackError as exc:
            logger.error("legacy geometry rollback failed; invalidating runtime geometry: %s", exc)
            with self._lock:
                self._status["stopped_phase"] = self._status["phase"]
                self.current_lock = None
                self._drift_monitor = None
                self._status.update(
                    phase="failed",
                    session_calibrated=False,
                    last_valid=False,
                    error=str(exc),
                    lock_moved=False,
                )
            try:
                self.on_degraded()
            except Exception as invalidate_exc:
                logger.error("runtime geometry invalidation failed after legacy rollback error: %s", invalidate_exc)
        except Exception as exc:
            if committed:
                logger.warning("geometry calibration post-commit update failed: %s", exc)
            else:
                with self._lock:
                    self._status["stopped_phase"] = self._status["phase"]
                    self._status["phase"] = "failed"
                    self._status["error"] = str(exc)
        finally:
            suppressed = self._suppressed_exposure
            self._suppressed_exposure = None
            if committed and self.restore_auto_exposure_on_success:
                handed_off = False
                if suppressed is not None and self.on_exposure_handoff is not None:
                    try:
                        self.on_exposure_handoff(float(suppressed))
                        handed_off = True
                    except Exception as exc:
                        logger.warning("geometry runtime exposure handoff failed; falling back to HW AE: %s", exc)
                if not handed_off:
                    try:
                        self._restore_exposure_controls(CAMERA_AUTO_EXPOSURE_ON)
                    except Exception as exc:
                        logger.warning("geometry hardware auto exposure resume failed: %s", exc)
            elif not committed:
                try:
                    self._restore_exposure_controls(exposure_snapshot)
                except Exception as exc:
                    logger.warning("geometry exposure restore failed: %s", exc)
            if self.led is not None:
                try:
                    self.led.clear(strict=True)
                except Exception:
                    pass
            try:
                self.on_resume()
            except Exception:
                pass

    def _prepare_drift_monitor(self, lock):
        if not hasattr(self.capture, "grab_fresh"):
            return None
        frame, _seq, _ts = self.capture.grab_fresh(settle_ms=0.0)
        if frame is None:
            return None
        from katrain.vision.geometry_drift import GeometryDriftMonitor

        horizontal = np.linalg.norm(lock.points[:, 1:] - lock.points[:, :-1], axis=2)
        vertical = np.linalg.norm(lock.points[1:] - lock.points[:-1], axis=2)
        spacing = float(np.median(np.concatenate([horizontal.ravel(), vertical.ravel()])))
        return GeometryDriftMonitor(frame, cell_spacing_px=spacing)

    def _init_drift_monitor(self, lock) -> None:
        self._drift_monitor = self._prepare_drift_monitor(lock)

    @_hardware_transaction
    def _relocate(self, scenario, *, trigger: str, allowed_phases) -> str | None:
        """外框重定位一次:占住互斥 → 取帧 → 选择器 → relock → 交付 → 发布。成功回 None,失败回原因串。

        **绝不亮灯**:`Scenario` 决定 allow_led,而且这里根本不把 `led` 交给 `CalibrationContext`(防御在两层)。
        **不写盘**:磁盘上那份是 LED 13 点的 golden reference,外框法是本次开机的运行时修正。
        **不挂起识别**(PRD §2.1 R3)。互斥从占住一直持有到**结果落定**(成功发布,或失败原因写进 status),
        期间 start / confirm_existing / 另一次 relocate 都进不来 —— 否则两边会互相覆盖 current_lock、phase 与错误。
        """
        with self._lock:
            if self._preflighting or self._relocating or (self._thread is not None and self._thread.is_alive()):
                raise CalibrationBusy("geometry calibration or relocation already running")
            if self._status["phase"] not in allowed_phases:
                raise ValueError("relocate is only available after drift, cancel or failure")
            if not self.allow_existing_reuse and not self._full_calibration_completed:
                raise ValueError("full calibration is required before relocation")
            if self.current_lock is None:
                raise ValueError("no existing geometry to relocate")
            if not self._is_ready(self.capture):
                # grab_fresh 在相机掉线/卡住时会超时退回**最后一帧旧图**(camera.py:611),而不是 None ——
                # 不挡在这里,就会拿挪动之前的画面「对齐」出一把旧位置的锁,还报 ready。
                raise ValueError("camera is not ready")
            self._relocating = True
            lock = self.current_lock
        reason = None
        try:
            new_lock, reason = self._compute_relocation(lock, scenario)
            if new_lock is not None:
                reason = self._adopt_relocated_lock(new_lock, trigger=trigger)
            return reason
        finally:
            with self._lock:
                # 失败原因在**放开互斥之前**落定:放开之后别的请求可能已经开始下一轮,再写就盖到下一轮身上。
                if reason is not None:
                    self._status["relocate_error"] = reason
                self._relocating = False

    def _compute_relocation(self, lock, scenario):
        from katrain.vision.calibration_strategy import CalibrationContext
        from katrain.vision.relock import relock_with_homography

        grab = getattr(self.capture, "grab_fresh", None)
        if grab is None:
            return None, "no_capture"
        frames, seqs = [], set()
        try:
            for _ in range(3):
                frame, seq, _ts = grab(settle_ms=0.0)  # grab_fresh 自己会把空闲的相机叫醒(develop 275625ec)
                # 同一个 seq = 超时退回的同一帧旧图。重复的帧会让外框法的「帧间稳定度」读成 0 抖动、置信度 1.0。
                if frame is not None and seq not in seqs:
                    seqs.add(seq)
                    frames.append(frame)
        except Exception as exc:  # 相机掉线:干净的失败,不是 500
            logger.warning("relocation could not read frames: %s", exc)
            return None, "no_frame"
        if not frames:
            return None, "no_frame"
        if len(frames) < 2:
            # 三次 grab_fresh 只拿到一个 seq = 相机卡住(连着但不出新帧),那一帧是超时退回的旧图,
            # 可能早于碰动。拿它对齐会把旧位置当新位置报 ready —— 健康的相机三次必是三帧新图。
            return None, "camera_stalled"
        height, width = frames[0].shape[:2]
        ctx = CalibrationContext(
            frames=frames, board=None, geometry=lock, led=None, capture=self.capture, out_size=int(lock.out_size)
        )
        # 选择器**不包 try**:OuterCornerStrategy 找不到盘回的是 ok=False,抛异常只可能是 bug ——
        # 也包括测试里那条「led 不许交给策略」的断言,包住就把结构闸吞了。
        out = self._get_selector().calibrate(scenario, ctx)
        if not out.ok or out.M is None:
            return None, out.reason or "relocate_failed"
        try:
            return (
                relock_with_homography(lock, out.M, out.Minv, frame_size=(width, height), confidence=out.confidence),
                None,
            )
        except ValueError as exc:  # orientation_ambiguous / moved_too_far / singular homography
            return None, str(exc)

    def _adopt_relocated_lock(self, lock, *, trigger: str) -> str | None:
        """**先交付、后发布**:on_success 成功之前,status() 不许说 ready,current_lock / revision 不许换
        (否则慢回调期间前端看到假 ready,回调失败后服务里还留着一把没交付的锁)。
        交付失败 ⇒ 旧锁与 revision 原样留着,降级、让下游清掉几何 —— 与漂移降级同一条出路。"""
        try:
            monitor = self._prepare_drift_monitor(lock)  # 要取一帧:相机可能正好掉线(同文件已有这种用例)
        except Exception as exc:
            logger.warning("relocation could not re-arm drift monitoring: %s", exc)
            return "drift_setup_failed"
        try:
            self.on_success(lock)
        except Exception as exc:
            logger.warning("relocated geometry could not be delivered: %s", exc)
            with self._lock:
                self._status.update(phase="degraded", error="board_moved", lock_moved=True)
            try:
                self.on_degraded()
            except Exception as invalidate_exc:
                logger.warning("on_degraded failed after relocation delivery failure: %s", invalidate_exc)
            return "delivery_failed"
        with self._lock:
            self.current_lock = lock
            self._drift_monitor = monitor
            self._geometry_revision += 1
            self._status.update(
                phase="ready",
                session_calibrated=True,
                last_valid=True,
                trigger=trigger,
                error=None,
                stopped_phase=None,
                relocate_error=None,
                lock_moved=False,
            )
            # 替换,不是合并:旧 metrics(比如 LED 标定的 inlier_count/rms_residual)描述的是
            # 已经不再使用的那把锁,留着会让界面把早已作废的「13/13 · RMS …」当成这把新锁的成绩单。
            self._status["metrics"] = {"relocated": 1.0}
        return None

    def relocate(self, trigger: str = "manual") -> dict:
        """用户按的「对齐外框」。**不要求空盘** —— 这颗键存在的理由正是盘上有子。

        走 `MANUAL_FALLBACK`:策略表里 `outer_corner` 排第一,`led_fiducial` 排第二但本轮**不接** ——
        `LedFiducialStrategy.is_applicable` 在 `ctx.led is None` 或 `ctx.board is None` 时就否决,
        而 `_compute_relocation` 传的 `CalibrationContext` 正是 `led=None`、`board=None`
        (前者是「LED 不为几何自动点亮」的硬规矩;后者这里压根没有识别出的盘面状态可传),
        它自己判不适用,不是因为「要求空盘」。
        """
        from katrain.vision.calibration_strategy import Scenario

        reason = self._relocate(Scenario.MANUAL_FALLBACK, trigger=trigger, allowed_phases=_RELOCATABLE_PHASES)
        if reason is not None:
            raise ValueError(reason)  # relocate_error 已在 _relocate 放开互斥之前写好
        return self.status()

    def _drift_loop(self) -> None:
        while not self._drift_stop.wait(1.0):
            monitor = self._drift_monitor
            if monitor is None or not hasattr(self.capture, "grab_fresh"):
                continue
            # RK3562 实测:没在下实体棋时这里每秒 ~0.5 s CPU(katrain 的 31%)。恢复后下一秒就检测,
            # 空闲期间被碰歪的盘在开局一秒内照样能发现。
            if self._drift_needed is not None and not self._drift_needed():
                continue
            with self._lock:
                if self._status["phase"] != "ready" or self._preflighting:
                    continue
            try:
                with self._hardware_use():
                    frame, _seq, _ts = self.capture.grab_fresh(settle_ms=0.0)
                    if frame is None:
                        continue
                    with self._lock:
                        if self._preflighting or self._status["phase"] != "ready" or monitor is not self._drift_monitor:
                            continue
                    with self._monitor_update_lock:
                        if self._monitor_reset_pending is monitor:
                            monitor.reset_streak()
                            self._monitor_reset_pending = None
                            continue
                        drift = monitor.update(frame)
                    self._apply_drift(drift, monitor=monitor)
            except CalibrationBusy:
                continue
            except Exception:
                time.sleep(0.1)

    def _apply_drift(self, drift, monitor=None) -> None:
        """On a ready→degraded transition, record it and invalidate downstream geometry.

        Without invalidation the vision worker keeps warping with the pre-drift matrix, so a
        bumped board yields confident-but-wrong detections (sub-cell shift → SyncStateMachine's
        confidence gate never fires) and wrong LED/voice guidance + wrong judging, with no
        recovery signal on the tsumego surface. When ``auto_relocate`` is on this first tries a
        silent outer-corner relocation (below); only when that is unavailable or fails does it
        degrade. Recovery from a degraded state is a fresh calibration or the user-pressed
        ``relocate()`` (degraded is terminal for confirm_existing — see
        test_confirm_existing_cannot_override_degraded_state).
        """
        if not drift.degraded:
            return
        with self._lock:
            if self._status["phase"] != "ready":
                return
            # 漂移线程用的是它那一轮开头缓存的 monitor;这期间若已换了新锁(手动对齐外框),
            # 旧 monitor 的结论作废。monitor=None(直接调用,如既有测试)时照旧处理。
            if monitor is not None and monitor is not self._drift_monitor:
                return
        reason = None
        # 先试着**自己找回来**(外框,不亮灯)。今天这里直接降级,而降级的出路是
        # 13 点 LED 流程 —— 那要求空盘,也就是「这局别下了」。
        # **这里不调 on_suspend**:挂起会让 recognition_ready 掉下来,PhysicalBoardGuard 就把对局屏
        # 卸载换成标定台 —— 正是这条路要避免的。代价是找回来之前 worker 还按旧几何识别几秒;
        # 翻开 AUTO_RELOCATE_ON_DRIFT 之前要先补「识别栅栏」(PRD §4 V1-c)。
        if self.auto_relocate:
            from katrain.vision.calibration_strategy import Scenario

            try:
                reason = self._relocate(
                    Scenario.RUNTIME_RECALIBRATION, trigger="auto_relocate", allowed_phases=frozenset({"ready"})
                )
            except (CalibrationBusy, ValueError) as exc:
                reason = str(exc)
            except Exception as exc:
                # 选择器/relock 里冒出来的不是「没找到盘」那种干净的失败(比如 cv2.error),
                # 而是真的异常。不接住就会从这里漏到 _drift_loop 的 `except Exception: sleep(0.1)`,
                # 服务停在 ready 上对一块已经歪了的盘继续按旧几何识别,还每秒静默重试。
                logger.warning("auto relocation failed: %s", exc, exc_info=True)
                reason = f"relocate_error:{type(exc).__name__}"
            if reason is None or reason == "delivery_failed":  # 成功;或 _adopt 已经降级过了
                return
        with self._lock:
            if self._status["phase"] != "ready":
                return
            self._status["phase"] = "degraded"
            self._status["error"] = "board_moved"
            self._status["relocate_error"] = reason
            self._status["lock_moved"] = True
            self._status["metrics"].update(shift_cells=drift.shift_cells, drift_response=drift.response)
        # Outside the lock: on_degraded fans out to the vision worker (IPC).
        self.on_degraded()
