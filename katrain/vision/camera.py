"""Camera lifecycle manager for Go board visual recognition on SBC devices."""

from __future__ import annotations

import glob
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass

import cv2
import numpy as np

from katrain.vision.auto_exposure import meter_brightness

logger = logging.getLogger(__name__)

# HBV UVC camera values observed through this board's V4L2/OpenCV backend.
# These are native V4L2 menu values, not OpenCV's backend-dependent 0.25/0.75
# aliases: on rk3562, writing 0.25 is rejected while 1.0 reliably selects
# manual exposure and 3.0 lets hardware AE converge.
CAMERA_AUTO_EXPOSURE_MANUAL = 1.0
CAMERA_AUTO_EXPOSURE_ON = 3.0

# Use the same proven board-brightness band as software AE.  A short run of
# consecutive in-band frames prevents locking on a transient while keeping the
# successful startup path bounded to a few frames before/after the handoff.
# 没人要画面超过这么久,读线程只出队不解码；恢复取帧时等待新画面。
# RK3562 实测:停在启动器时 1080p 持续解码占 katrain CPU 的 33%。
CAMERA_IDLE_AFTER_S = 3.0
HARDWARE_AE_TARGET_LO = 120.0
HARDWARE_AE_TARGET_HI = 170.0
HARDWARE_AE_STABLE_FRAMES = 3
HARDWARE_AE_CONVERGENCE_FRAMES = 90
HARDWARE_AE_LOCK_SETTLE_FRAMES = 3
HARDWARE_AE_LOCK_VERIFY_FRAMES = 6


def _auto_exposure_readback_matches(target: float, readback: float) -> bool:
    """Verify that the driver accepted the requested native V4L2 menu value."""
    if not np.isfinite(readback):
        return False
    return abs(target - readback) <= 0.01


def _exposure_readback_matches(target: float, readback: float) -> bool:
    """Verify an exposure readback using the camera's existing tolerance."""
    if not np.isfinite(target) or not np.isfinite(readback):
        return False
    return abs(readback - target) <= max(1.0, 0.1 * abs(target))


def _canonical_auto_exposure(value: float) -> float:
    """Normalize tolerant native-mode readbacks to values safe for replay."""
    for native_mode in (CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON):
        if _auto_exposure_readback_matches(native_mode, value):
            return native_mode
    return value


def _device_to_capture_arg(device_id: int | str) -> str | int:
    """Convert device ID to the argument for cv2.VideoCapture.

    On Linux with high device numbers (e.g. /dev/video73 for USB cameras on
    Rockchip SBCs), OpenCV's V4L2 backend can't open by integer index.
    Using the path string with CAP_ANY (auto backend selection) works reliably.
    """
    if isinstance(device_id, str):
        return device_id  # Already a path like "/dev/video73"
    if sys.platform == "linux" and device_id > 9:
        return f"/dev/video{device_id}"
    return device_id


def _get_camera_name(device_id: int | str) -> str | None:
    """Read the V4L2 device name from sysfs (Linux only).

    Returns e.g. "USB Camera: USB Camera" or a model-specific string.
    This name is stable across reconnections for the same physical device.
    """
    if sys.platform != "linux":
        return None
    if isinstance(device_id, str):
        node = os.path.basename(os.path.realpath(device_id))
        if not node.startswith("video") or not node[5:].isdigit():
            return None
        dev_num = node[5:]
    else:
        dev_num = str(device_id)
    try:
        with open(f"/sys/class/video4linux/video{dev_num}/name") as f:
            return f.read().strip()
    except OSError:
        return None


def _find_device_by_name(name: str, original_id: int | str) -> int | None:
    """Scan all /dev/video* devices to find one matching *name*.

    Skips the original device ID (already known to be gone).
    Returns the device number, or None if not found.
    """
    if sys.platform != "linux":
        return None
    orig_num = str(original_id).replace("/dev/video", "")
    for entry in sorted(glob.glob("/sys/class/video4linux/video*")):
        dev_num = entry.rsplit("video", 1)[-1]
        if dev_num == orig_num:
            continue
        try:
            with open(os.path.join(entry, "name")) as f:
                dev_name = f.read().strip()
            if dev_name == name and os.path.exists(f"/dev/video{dev_num}"):
                return int(dev_num)
        except (OSError, ValueError):
            continue
    return None


@dataclass(frozen=True)
class FrameMetadata:
    """Camera-owner facts saved with one frame, never inferred by a later reader."""

    stream_generation: int
    frame_seq: int
    camera_read_monotonic: float
    controls_requested_generation: int
    controls_applied_generation: int | None
    controls_effective: bool | None
    controls_completed_at: float | None
    ownership_known: bool
    advisory: bool = False
    exposure: float | None = None
    auto_exposure: float | None = None
    gain: float | None = None


class CameraManager:
    """Manages a single camera with a background reader thread.

    A dedicated thread continuously reads frames from the camera, ensuring
    that ``read_frame()`` always returns the **latest** frame rather than a
    stale buffered one.  This is critical on SBCs where heavy processing
    (YOLO inference ~600ms) causes OpenCV's internal buffer to fill up.
    """

    RECONNECT_COOLDOWN = 5.0  # seconds between reconnect attempts
    READER_JOIN_TIMEOUT_S = 2.0

    def __init__(
        self,
        device_id: int | str = 0,
        width: int = 1280,
        height: int = 720,
        warmup_seconds: float = 2.0,
        lock_exposure: bool = False,
        exposure: float | None = None,
        lock_awb: bool = False,
    ) -> None:
        """Initialize with device ID (int) or path (e.g. "/dev/video73").

        ``lock_exposure``/``lock_awb`` disable auto exposure / white balance so a
        lit LED can't trigger global auto-darkening that crushes black stones into
        the background (plan §3.1). A non-None ``exposure`` is a fixed manual value.
        With ``exposure=None``, hardware AE first converges and its sensor state is
        then frozen without replaying its unreliable exposure readback.
        """
        self._device_id = device_id
        self._capture_arg = _device_to_capture_arg(device_id)
        self._width = width
        self._height = height
        self._warmup_seconds = warmup_seconds
        self._lock_exposure = lock_exposure
        self._exposure = exposure
        self._lock_awb = lock_awb
        self._cap: cv2.VideoCapture | None = None
        self._connected = False
        self._last_reconnect_attempt = 0.0
        self._arrival_pending = False
        self._capture_identity: tuple[int, int, int] | None = None
        self._camera_name: str | None = None  # V4L2 device name for reconnection
        # Background reader thread state
        self._reader_thread: threading.Thread | None = None
        self._latest_frame: np.ndarray | None = None
        self._latest_metadata: FrameMetadata | None = None
        self._stream_generation = 0
        self._frame_seq = 0  # increments per frame read (under _frame_lock)
        self._frame_ts = 0.0  # time.monotonic() when the frame was read
        # 最近一次有人要画面(read_frame / grab_fresh)的时刻;超过 CAMERA_IDLE_AFTER_S 没人要就停止解码，只排空缓冲。
        self._last_demand = time.monotonic()
        self._fresh_after = 0.0
        self._frame_lock = threading.Lock()
        # Runtime camera controls (software AE): requests are queued here and applied
        # by the reader thread between reads — cv2.VideoCapture is not thread-safe.
        self._pending_controls: dict[str, float] = {}
        self._pending_controls_generation = 0
        self._controls_generation = 0
        self._controls_lock = threading.Lock()
        self._controls_effective: bool | None = None  # None = no verified control result yet
        self._controls_applied_generation: int | None = None
        self._controls_completed_at: float | None = None
        self._controls_advisory = False
        self._initial_exposure: float | None = None  # readback at open()
        self._current_auto_exposure: float | None = None
        self._current_exposure: float | None = None
        # Last successfully verified runtime controls. These survive close/open so
        # reconnect does not depend on process- or driver-persisted UVC state.
        self._desired_auto_exposure: float | None = None
        self._desired_exposure: float | None = None
        self._desired_gain: float | None = None
        self._explicit_auto_exposure: float | None = None
        self._explicit_exposure: float | None = None
        self._explicit_gain: float | None = None
        self._stop_event = threading.Event()
        self._grab_abort = threading.Event()
        self._lifecycle_lock = threading.RLock()

    @property
    def is_connected(self) -> bool:
        """Whether the camera is currently open and readable."""
        with self._frame_lock:
            return bool(
                self._connected and self._cap is not None and self._cap.isOpened() and self._latest_frame is not None
            )

    def open(self) -> bool:
        """Open the camera device and start the background reader thread."""
        with self._lifecycle_lock:
            return self._open_locked()

    def _open_locked(self) -> bool:
        self.close()
        if self._reader_thread is not None:
            # A native read may outlive the bounded join. Never overlap readers.
            return False
        if self._configured_path_missing():
            return False
        self._capture_identity = self._node_identity()
        with self._controls_lock:
            self._controls_effective = None
            self._controls_applied_generation = None
            self._controls_completed_at = None
            self._controls_advisory = False
            open_generation = self._controls_generation
            desired_auto_exposure = self._desired_auto_exposure
            desired_exposure = self._desired_exposure
            desired_gain = self._desired_gain
            self._explicit_auto_exposure = None
            self._explicit_exposure = None
            self._explicit_gain = None
        cap = cv2.VideoCapture(self._capture_arg)
        if cap.isOpened():
            # Use MJPEG to reduce USB bandwidth (critical for USB cameras on SBC)
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self._width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self._height)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

            actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
            actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            fourcc_raw = int(cap.get(cv2.CAP_PROP_FOURCC))
            fourcc_str = "".join(chr((fourcc_raw >> (8 * i)) & 0xFF) for i in range(4))
            logger.info(
                "Camera %s opened: %dx%d format=%s (threaded reader)",
                self._device_id,
                actual_w,
                actual_h,
                fourcc_str,
            )

            # Record V4L2 device name for reconnection after device renumbering
            if self._camera_name is None:
                self._camera_name = _get_camera_name(self._device_id)
                if self._camera_name:
                    logger.info("Camera identity recorded: %r", self._camera_name)

            # Enable auto-focus if supported
            cap.set(cv2.CAP_PROP_AUTOFOCUS, 1)

            # The SBC's HBV camera has no working manual WB — disabling auto-WB
            # leaves a strong red cast. UVC state persists across processes, so
            # explicitly restore auto-WB unless the caller asked to lock it.
            if self._lock_awb:
                cap.set(cv2.CAP_PROP_AUTO_WB, 0)
            else:
                cap.set(cv2.CAP_PROP_AUTO_WB, 1)

            # Optionally lock exposure / white balance for capture (plan §3.1).
            # With no portable fixed exposure value, let hardware AE reach the
            # proven brightness band and then freeze its native sensor state.  Do
            # not read exposure_absolute back and replay it: this camera reports a
            # value (for example 5000) that is not safe to write after a restart.
            replaying_runtime_controls = desired_auto_exposure is not None
            auto_then_lock = bool(
                self._lock_exposure
                and self._exposure is None
                and desired_exposure is None
                and desired_auto_exposure in (None, CAMERA_AUTO_EXPOSURE_MANUAL)
            )
            auto_exposure = (
                desired_auto_exposure
                if desired_auto_exposure is not None
                else CAMERA_AUTO_EXPOSURE_MANUAL if self._lock_exposure else CAMERA_AUTO_EXPOSURE_ON
            )
            exposure = desired_exposure if desired_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL else None
            if desired_auto_exposure is None and self._lock_exposure:
                exposure = self._exposure
            lock_verified: bool | None = None
            auto_write_ok = auto_exposure is None
            exposure_write_ok = exposure is None
            if auto_then_lock:
                lock_verified = self._converge_hardware_ae_then_lock(cap)
            elif auto_exposure is not None:
                try:
                    auto_write_ok = bool(cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, auto_exposure))
                except cv2.error as exc:
                    logger.warning("Camera %s auto-exposure restore failed: %s", self._device_id, exc)
                    auto_write_ok = False
            if exposure is not None:
                try:
                    exposure_write_ok = bool(cap.set(cv2.CAP_PROP_EXPOSURE, exposure))
                except cv2.error as exc:
                    logger.warning("Camera %s exposure restore failed: %s", self._device_id, exc)
                    exposure_write_ok = False
            try:
                current_auto_exposure = float(cap.get(cv2.CAP_PROP_AUTO_EXPOSURE))
            except (cv2.error, TypeError, ValueError):
                current_auto_exposure = None
            try:
                current_exposure = float(cap.get(cv2.CAP_PROP_EXPOSURE))
            except (cv2.error, TypeError, ValueError):
                current_exposure = None
            if current_auto_exposure is not None and not np.isfinite(current_auto_exposure):
                current_auto_exposure = None
            if current_exposure is not None and not np.isfinite(current_exposure):
                current_exposure = None
            gain_write_ok = True
            current_gain: float | None = None
            gain_ok = True
            if replaying_runtime_controls and desired_gain is not None:
                try:
                    gain_write_ok = bool(cap.set(cv2.CAP_PROP_GAIN, desired_gain))
                except cv2.error as exc:
                    logger.warning("Camera %s gain restore failed: %s", self._device_id, exc)
                    gain_write_ok = False
                try:
                    current_gain = float(cap.get(cv2.CAP_PROP_GAIN))
                except (cv2.error, TypeError, ValueError):
                    current_gain = None
                if current_gain is not None and not np.isfinite(current_gain):
                    current_gain = None
                gain_ok = bool(
                    gain_write_ok
                    and current_gain is not None
                    and _exposure_readback_matches(desired_gain, current_gain)
                )
            replay_ok = False
            if replaying_runtime_controls:
                replay_ok = bool(
                    auto_write_ok
                    and current_auto_exposure is not None
                    and _auto_exposure_readback_matches(auto_exposure, current_auto_exposure)
                )
                if exposure is not None:
                    replay_ok = bool(
                        replay_ok
                        and exposure_write_ok
                        and current_exposure is not None
                        and _exposure_readback_matches(exposure, current_exposure)
                    )
                if desired_gain is not None:
                    replay_ok = bool(replay_ok and gain_ok)
            with self._controls_lock:
                self._current_auto_exposure = current_auto_exposure
                self._current_exposure = current_exposure
                self._initial_exposure = current_exposure  # AE seed value
                if auto_then_lock and open_generation == self._controls_generation and not self._pending_controls:
                    self._controls_effective = lock_verified
                    self._desired_auto_exposure = (
                        CAMERA_AUTO_EXPOSURE_MANUAL if lock_verified else CAMERA_AUTO_EXPOSURE_ON
                    )
                    self._desired_exposure = None
                    self._explicit_auto_exposure = self._desired_auto_exposure
                    self._explicit_exposure = None
                elif (
                    replaying_runtime_controls
                    and open_generation == self._controls_generation
                    and not self._pending_controls
                ):
                    self._controls_effective = replay_ok
                    if replay_ok:
                        self._explicit_auto_exposure = _canonical_auto_exposure(auto_exposure)
                        self._explicit_exposure = float(exposure) if exposure is not None else None
                        self._explicit_gain = float(desired_gain) if desired_gain is not None else None
                elif (
                    not self._lock_exposure
                    and open_generation == self._controls_generation
                    and not self._pending_controls
                ):
                    self._controls_effective = bool(
                        auto_write_ok
                        and current_auto_exposure is not None
                        and _auto_exposure_readback_matches(CAMERA_AUTO_EXPOSURE_ON, current_auto_exposure)
                    )
                    self._explicit_auto_exposure = CAMERA_AUTO_EXPOSURE_ON if self._controls_effective else None
                    self._explicit_exposure = None
                elif (
                    self._lock_exposure
                    and exposure is not None
                    and open_generation == self._controls_generation
                    and not self._pending_controls
                ):
                    fixed_ok = bool(
                        auto_write_ok
                        and exposure_write_ok
                        and current_auto_exposure is not None
                        and _auto_exposure_readback_matches(CAMERA_AUTO_EXPOSURE_MANUAL, current_auto_exposure)
                        and current_exposure is not None
                        and _exposure_readback_matches(exposure, current_exposure)
                    )
                    if fixed_ok:
                        self._explicit_auto_exposure = CAMERA_AUTO_EXPOSURE_MANUAL
                        self._explicit_exposure = float(exposure)
                self._controls_applied_generation = open_generation
                self._controls_completed_at = time.monotonic()
                self._controls_advisory = bool(
                    open_generation == self._controls_generation
                    and not self._pending_controls
                    and self._controls_effective is False
                    and self._known_advisory_backend(cap)
                )

            # Drain frames to let auto-focus and auto-exposure settle
            if self._warmup_seconds > 0:
                deadline = time.monotonic() + self._warmup_seconds
                while time.monotonic() < deadline:
                    cap.read()
                logger.info("Camera %s focus stabilized (%.1fs warmup)", self._device_id, self._warmup_seconds)

            with self._frame_lock:
                self._stream_generation += 1
                self._cap = cap
                self._connected = True

            # Start background reader thread
            self._stop_event = threading.Event()
            self._grab_abort.clear()
            self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True, name="cam-reader")
            self._reader_thread.start()
            return True
        cap.release()
        logger.warning("Failed to open camera %s", self._device_id)
        return False

    def close(self) -> None:
        """Stop the reader thread and release the camera device."""
        with self._lifecycle_lock:
            self._close_locked()

    def _close_locked(self) -> None:
        self._stop_event.set()
        self._grab_abort.set()
        with self._frame_lock:
            self._connected = False
            self._latest_frame = None
            self._latest_metadata = None
        if self._reader_thread is not None:
            # Thread.start() can fail after capture acquisition; unstarted threads cannot be joined.
            if self._reader_thread.ident is not None:
                self._reader_thread.join(timeout=self.READER_JOIN_TIMEOUT_S)
            if self._reader_thread.is_alive():
                logger.warning("Camera %s reader is still stopping; deferring reopen", self._device_id)
                return  # The reader releases its own capture in finally.
            self._reader_thread = None
        if self._cap is not None:
            self._cap.release()
            self._cap = None
            self._connected = False
            with self._frame_lock:
                self._latest_frame = None
                self._latest_metadata = None
            logger.info("Camera %s closed", self._device_id)

    def handle_device_event(self, action: str) -> None:
        """Register a matching processed event on the existing lifecycle owner.

        Arrival grants one immediate retry. Removal invalidates the old frame and
        stops its reader, whose bounded-close guard still prevents overlap.
        """
        with self._lifecycle_lock:
            if action == "remove":
                self._arrival_pending = False
                self._close_locked()
            elif action == "add":
                # The monitor coalesces duplicate adds. A distinct arrival can
                # replace the same alias even when the preceding remove was lost.
                if self._connected:
                    self._close_locked()
                self._arrival_pending = True

    def reconcile_device(self) -> None:
        """Retire a vanished/replaced Linux node even if cached frames look ready."""
        with self._lifecycle_lock:
            if not self._connected:
                return
            if self._configured_path_missing():
                self._close_locked()
            elif self._capture_identity is not None and self._node_identity() != self._capture_identity:
                self._close_locked()
                self._arrival_pending = True

    def _node_identity(self) -> tuple[int, int, int] | None:
        if sys.platform != "linux" or not isinstance(self._capture_arg, str) or not os.path.isabs(self._capture_arg):
            return None
        try:
            node = os.stat(self._capture_arg)
            return node.st_dev, node.st_ino, node.st_rdev
        except OSError:
            return None

    def _configured_path_missing(self) -> bool:
        return bool(
            sys.platform == "linux"
            and isinstance(self._capture_arg, str)
            and os.path.isabs(self._capture_arg)
            and not os.path.exists(self._capture_arg)
        )

    def _request_frame(self) -> None:
        now = time.monotonic()
        with self._frame_lock:
            if now - self._last_demand > CAMERA_IDLE_AFTER_S:
                # The old cache survived while the reader was only draining UVC buffers.
                self._fresh_after = now
            self._last_demand = now

    def read_frame(self) -> np.ndarray | None:
        """Return the latest frame captured by the background thread.

        Always returns the freshest available frame, never a stale buffered
        one.  Returns None if the camera is disconnected.
        """
        self._request_frame()
        if not self._connected:
            return self._try_reconnect()

        with self._frame_lock:
            return (
                self._latest_frame.copy()
                if self._latest_frame is not None and (not self._fresh_after or self._frame_ts > self._fresh_after)
                else None
            )

    def read_frame_identified(self) -> tuple[np.ndarray | None, int, float]:
        """read_frame() plus the frame's reader sequence and monotonic timestamp, taken under one lock."""
        self._request_frame()
        if not self._connected:
            return self._try_reconnect(), self._frame_seq, self._frame_ts
        with self._frame_lock:
            frame = (
                self._latest_frame.copy()
                if self._latest_frame is not None and (not self._fresh_after or self._frame_ts > self._fresh_after)
                else None
            )
            return frame, self._frame_seq, self._frame_ts

    def read_frame_with_metadata(self) -> tuple[np.ndarray | None, FrameMetadata | None]:
        """Return a copied frame and its immutable owner facts from one publication."""
        self._request_frame()
        if not self._connected:
            self._try_reconnect()
        with self._frame_lock:
            if (
                self._latest_frame is None
                or self._latest_metadata is None
                or (self._fresh_after and self._frame_ts <= self._fresh_after)
            ):
                return None, None
            return self._latest_frame.copy(), self._latest_metadata

    def is_frame_metadata_current(self, metadata: FrameMetadata) -> bool:
        """Check live ownership without changing the historical frame's stamp."""
        if not isinstance(metadata, FrameMetadata):
            return False
        with self._controls_lock, self._frame_lock:
            return bool(
                metadata.ownership_known
                and self._connected
                and self._cap is not None
                and self._cap.isOpened()
                and self._latest_frame is not None
                and not self._stop_event.is_set()
                and not self._pending_controls
                and metadata.controls_requested_generation == metadata.controls_applied_generation
                and metadata.controls_effective is not None
                and metadata.controls_completed_at is not None
                and metadata.stream_generation == self._stream_generation
                and self._controls_snapshot_locked()
                == (
                    metadata.controls_requested_generation,
                    metadata.controls_applied_generation,
                    metadata.controls_effective,
                    metadata.controls_completed_at,
                    metadata.advisory,
                )
            )

    # ------------------------------------------------------------------
    # Background reader
    # ------------------------------------------------------------------

    def _reader_loop(self) -> None:
        """Continuously read frames in background, keeping only the latest."""
        cap, stop = self._cap, self._stop_event
        try:
            self._read_frames(cap, stop)
        finally:
            # Never acquire the lifecycle lock here: close() joins this thread
            # while holding it. No replacement can open before this reader exits.
            cap.release()
            with self._frame_lock:
                if self._cap is cap:
                    self._cap = None
                    self._connected = False
                    self._latest_frame = None
                    self._latest_metadata = None

    def _read_frames(self, cap, stop: threading.Event) -> None:
        while not stop.is_set():
            self._apply_pending_controls()
            now = time.monotonic()
            idle = now - self._last_demand > CAMERA_IDLE_AFTER_S
            grab = getattr(cap, "grab", None)
            if idle and callable(grab):
                # 没人要画面:只出队不解码。缓冲照常清空 —— grab_fresh 的时间戳闸靠「读出即盖章」,
                # 不能让缓冲里攒下旧帧、恢复时被盖上新时间。RK3562 上 1080p 解码占 katrain 的 33%。
                try:
                    ok = grab()
                except cv2.error as exc:
                    logger.warning("Camera %s grab error: %s", self._device_id, exc)
                    self._mark_disconnected()
                    return
                if not ok:
                    logger.warning("Camera %s grab failed", self._device_id)
                    self._mark_disconnected()
                    return
                continue
            # Keep the pre-read owner: a request or completed operation during
            # native read makes this frame ambiguous, even if effectiveness is
            # True both before and after the transition.
            with self._controls_lock, self._frame_lock:
                stream_generation = self._stream_generation
                controls = self._controls_snapshot_locked()
                exp_meta = (self._explicit_exposure, self._explicit_auto_exposure, self._explicit_gain)
            try:
                ret, frame = cap.read()
            except cv2.error as exc:
                logger.warning("Camera %s read error: %s", self._device_id, exc)
                self._mark_disconnected()
                return

            if not ret or frame is None:
                logger.warning("Camera %s returned empty frame", self._device_id)
                self._mark_disconnected()
                return

            read_at = time.monotonic()
            with self._controls_lock, self._frame_lock:
                if stop.is_set():
                    return
                self._latest_frame = frame
                self._frame_seq += 1
                self._frame_ts = read_at
                requested, applied, effective, completed, advisory = controls
                ownership_known = (
                    stream_generation == self._stream_generation and controls == self._controls_snapshot_locked()
                )
                exp_val, auto_val, gain_val = exp_meta
                self._latest_metadata = FrameMetadata(
                    stream_generation=stream_generation,
                    frame_seq=self._frame_seq,
                    camera_read_monotonic=read_at,
                    controls_requested_generation=requested,
                    controls_applied_generation=applied,
                    controls_effective=effective,
                    controls_completed_at=completed,
                    ownership_known=ownership_known,
                    advisory=advisory and ownership_known,
                    exposure=exp_val if ownership_known else None,
                    auto_exposure=auto_val if ownership_known else None,
                    gain=gain_val if ownership_known else None,
                )

    # ------------------------------------------------------------------
    # Runtime camera controls (software AE)
    # ------------------------------------------------------------------

    @staticmethod
    def _brightness_is_stable(cap: cv2.VideoCapture, max_frames: int) -> bool:
        consecutive = 0
        for _ in range(max_frames):
            try:
                ok, frame = cap.read()
            except (cv2.error, TypeError, ValueError):
                ok, frame = False, None
            if not ok or frame is None:
                consecutive = 0
                continue
            stats = meter_brightness(frame)
            if HARDWARE_AE_TARGET_LO <= stats.median <= HARDWARE_AE_TARGET_HI and stats.clip_frac <= 0.02:
                consecutive += 1
                if consecutive >= HARDWARE_AE_STABLE_FRAMES:
                    return True
            else:
                consecutive = 0
        return False

    def _set_auto_exposure_mode(self, cap: cv2.VideoCapture, target: float) -> bool:
        try:
            write_ok = bool(cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, target))
            readback = float(cap.get(cv2.CAP_PROP_AUTO_EXPOSURE))
        except (cv2.error, TypeError, ValueError) as exc:
            logger.warning("Camera %s auto-exposure mode change failed: %s", self._device_id, exc)
            return False
        return write_ok and _auto_exposure_readback_matches(target, readback)

    def _converge_hardware_ae_then_lock(self, cap: cv2.VideoCapture) -> bool:
        """Converge with native hardware AE, then freeze it without replaying exposure."""
        if not self._set_auto_exposure_mode(cap, CAMERA_AUTO_EXPOSURE_ON):
            self._set_auto_exposure_mode(cap, CAMERA_AUTO_EXPOSURE_ON)
            return False
        if not self._brightness_is_stable(cap, HARDWARE_AE_CONVERGENCE_FRAMES):
            logger.warning("Camera %s hardware AE did not reach the target brightness band", self._device_id)
            self._set_auto_exposure_mode(cap, CAMERA_AUTO_EXPOSURE_ON)
            return False
        if not self._set_auto_exposure_mode(cap, CAMERA_AUTO_EXPOSURE_MANUAL):
            self._set_auto_exposure_mode(cap, CAMERA_AUTO_EXPOSURE_ON)
            return False
        for _ in range(HARDWARE_AE_LOCK_SETTLE_FRAMES):
            try:
                cap.read()
            except cv2.error:
                pass
        if not self._brightness_is_stable(cap, HARDWARE_AE_LOCK_VERIFY_FRAMES):
            logger.warning("Camera %s brightness changed after locking hardware AE", self._device_id)
            self._set_auto_exposure_mode(cap, CAMERA_AUTO_EXPOSURE_ON)
            return False
        return True

    def request_controls(
        self,
        exposure: float | None = None,
        auto_exposure: float | None = None,
        gain: float | None = None,
    ) -> None:
        """Queue camera control changes; the reader thread applies them between reads."""
        requested = {}
        if auto_exposure is not None:
            requested["auto_exposure"] = float(auto_exposure)
        if exposure is not None:
            requested["exposure"] = float(exposure)
        if gain is not None:
            requested["gain"] = float(gain)
        if not requested:
            return
        with self._controls_lock:
            self._controls_generation += 1
            self._pending_controls_generation = self._controls_generation
            self._controls_advisory = False
            if not all(bool(np.isfinite(value)) for value in requested.values()):
                self._pending_controls = {}
                self._controls_effective = False
                return
            self._pending_controls.update(requested)
            # Do not let a caller mistake the preceding control batch's result for
            # this queued request. The reader thread replaces None with its readback.
            self._controls_effective = None

    @property
    def controls_generation(self) -> int:
        with self._controls_lock:
            return self._controls_generation

    @property
    def explicit_exposure(self) -> float | None:
        with self._controls_lock:
            return self._explicit_exposure

    @property
    def controls_effective(self) -> bool | None:
        """Whether the last applied control change actually took (None = never attempted).

        macOS AVFoundation silently rejects UVC exposure controls — the readback check
        catches that so software AE can fall back to advisory mode."""
        with self._controls_lock:
            return self._controls_effective

    @property
    def initial_exposure(self) -> float | None:
        """Exposure readback at open() — seed value for the software-AE controller."""
        with self._controls_lock:
            return self._initial_exposure

    @property
    def current_auto_exposure(self) -> float | None:
        """Last native auto-exposure mode read by the camera-owning thread."""
        with self._controls_lock:
            return self._current_auto_exposure

    @property
    def current_exposure(self) -> float | None:
        """Last exposure value read by the camera-owning thread."""
        with self._controls_lock:
            return self._current_exposure

    def _controls_snapshot_locked(self) -> tuple[int, int | None, bool | None, float | None, bool]:
        return (
            self._controls_generation,
            self._controls_applied_generation,
            self._controls_effective,
            self._controls_completed_at,
            self._controls_advisory,
        )

    @staticmethod
    def _known_advisory_backend(cap) -> bool:
        """Only this known backend limitation permits completed advisory evidence."""
        if sys.platform != "darwin":
            return False
        try:
            return cap.getBackendName() == "AVFOUNDATION"
        except (AttributeError, cv2.error):
            return False

    def _apply_pending_controls(self) -> None:
        with self._controls_lock:
            if not self._pending_controls:
                return
            pending, self._pending_controls = self._pending_controls, {}
            batch_generation = self._pending_controls_generation
        if self._cap is None:
            return
        auto_write_ok = "auto_exposure" not in pending
        exposure_write_ok = "exposure" not in pending
        gain_write_ok = "gain" not in pending
        hardware_lock_request = bool(
            self._lock_exposure
            and self._exposure is None
            and pending.get("auto_exposure") == CAMERA_AUTO_EXPOSURE_MANUAL
            and "exposure" not in pending
        )
        if hardware_lock_request:
            auto_write_ok = self._converge_hardware_ae_then_lock(self._cap)
        elif "auto_exposure" in pending:
            target = pending["auto_exposure"]
            try:
                auto_write_ok = bool(self._cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, target))
            except cv2.error as exc:
                logger.warning("Camera %s auto-exposure apply failed: %s", self._device_id, exc)
                auto_write_ok = False
        if "exposure" in pending:
            target = pending["exposure"]
            try:
                exposure_write_ok = bool(self._cap.set(cv2.CAP_PROP_EXPOSURE, target))
            except cv2.error as exc:
                logger.warning("Camera %s exposure apply failed: %s", self._device_id, exc)
                exposure_write_ok = False
        if "gain" in pending:
            target = pending["gain"]
            try:
                gain_write_ok = bool(self._cap.set(cv2.CAP_PROP_GAIN, target))
            except cv2.error as exc:
                logger.warning("Camera %s gain apply failed: %s", self._device_id, exc)
                gain_write_ok = False
        try:
            auto_readback = float(self._cap.get(cv2.CAP_PROP_AUTO_EXPOSURE))
        except (cv2.error, TypeError, ValueError) as exc:
            logger.warning("Camera %s auto-exposure readback failed: %s", self._device_id, exc)
            auto_readback = None
        try:
            exposure_readback = float(self._cap.get(cv2.CAP_PROP_EXPOSURE))
        except (cv2.error, TypeError, ValueError) as exc:
            logger.warning("Camera %s exposure readback failed: %s", self._device_id, exc)
            exposure_readback = None
        gain_readback: float | None = None
        gain_valid = True
        if "gain" in pending:
            try:
                gain_readback = float(self._cap.get(cv2.CAP_PROP_GAIN))
            except (cv2.error, TypeError, ValueError) as exc:
                logger.warning("Camera %s gain readback failed: %s", self._device_id, exc)
                gain_readback = None
            gain_valid = gain_readback is not None and bool(np.isfinite(gain_readback))
        auto_valid = auto_readback is not None and bool(np.isfinite(auto_readback))
        exposure_valid = exposure_readback is not None and bool(np.isfinite(exposure_readback))
        auto_ok = (
            auto_write_ok
            and auto_valid
            and (
                "auto_exposure" not in pending
                or _auto_exposure_readback_matches(pending["auto_exposure"], auto_readback)
            )
        )
        exposure_ok = exposure_write_ok and (
            "exposure" not in pending
            or (exposure_valid and _exposure_readback_matches(pending["exposure"], exposure_readback))
        )
        gain_ok = gain_write_ok and (
            "gain" not in pending or (gain_valid and _exposure_readback_matches(pending["gain"], gain_readback))
        )
        manual_without_exposure = (
            pending.get("auto_exposure") == CAMERA_AUTO_EXPOSURE_MANUAL and "exposure" not in pending
        )
        legacy_manual_needs_readback = manual_without_exposure and not hardware_lock_request
        batch_ok = auto_ok and exposure_ok and gain_ok and (not legacy_manual_needs_readback or exposure_valid)
        advisory_backend = self._known_advisory_backend(self._cap) if not batch_ok else False
        with self._controls_lock:
            self._current_auto_exposure = auto_readback if auto_valid else None
            self._current_exposure = exposure_readback if exposure_valid else None
            if batch_ok:
                desired_auto_exposure = pending.get("auto_exposure", auto_readback)
                self._desired_auto_exposure = _canonical_auto_exposure(desired_auto_exposure)
                self._explicit_auto_exposure = self._desired_auto_exposure
                if "exposure" in pending:
                    self._desired_exposure = pending["exposure"]
                    self._explicit_exposure = float(pending["exposure"])
                elif manual_without_exposure or self._desired_auto_exposure == CAMERA_AUTO_EXPOSURE_ON:
                    self._desired_exposure = None
                    self._explicit_exposure = None
                if "gain" in pending:
                    self._desired_gain = float(pending["gain"])
                    self._explicit_gain = float(pending["gain"])
            elif hardware_lock_request:
                self._desired_auto_exposure = CAMERA_AUTO_EXPOSURE_ON
                self._desired_exposure = None
                self._explicit_auto_exposure = CAMERA_AUTO_EXPOSURE_ON
                self._explicit_exposure = None
            else:
                if "exposure" in pending or "auto_exposure" in pending:
                    self._explicit_exposure = None
                if "auto_exposure" in pending:
                    self._explicit_auto_exposure = (
                        _canonical_auto_exposure(pending["auto_exposure"]) if auto_ok else None
                    )
                if "gain" in pending:
                    self._explicit_gain = None
            self._controls_applied_generation = batch_generation
            self._controls_completed_at = time.monotonic()
            if batch_generation == self._controls_generation:
                self._controls_effective = batch_ok
                self._controls_advisory = advisory_backend

    # ------------------------------------------------------------------
    # Fresh-frame grab (capture path)
    # ------------------------------------------------------------------

    def abort_grab_fresh(self) -> None:
        """Wake any thread waiting inside ``grab_fresh`` (used by shutdown / USB recovery)."""
        self._grab_abort.set()

    def clear_grab_abort(self) -> None:
        """Clear a prior grab_fresh abort signal when the camera remains open."""
        if not self._stop_event.is_set():
            self._grab_abort.clear()

    def grab_fresh(
        self, after_ts: float | None = None, settle_ms: float = 150.0, timeout: float = 2.0
    ) -> tuple[np.ndarray | None, int, float]:
        """Return ``(frame, seq, ts)`` for a frame read after ``after_ts + settle``.

        Correctness comes from the **timestamp gate**: because the background
        reader stamps ``time.monotonic()`` on every frame it reads, waiting for
        ``ts > after_ts + settle`` guarantees a frame captured after the LED was
        lit and settled — regardless of any OpenCV buffer depth (plan §3.1). On
        timeout it returns ``(None, seq, ts)``; an old frame is never fresh.
        """
        if self._grab_abort.is_set() or self._stop_event.is_set():
            with self._frame_lock:
                return None, self._frame_seq, self._frame_ts
        self._request_frame()
        if after_ts is None:
            after_ts = time.monotonic()
        target = max(after_ts + settle_ms / 1000.0, self._fresh_after)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._grab_abort.is_set() or self._stop_event.is_set():
                break
            self._request_frame()
            with self._frame_lock:
                frame, seq, ts = self._latest_frame, self._frame_seq, self._frame_ts
            if frame is not None and ts > target:
                return frame.copy(), seq, ts
            if self._grab_abort.wait(0.005) or self._stop_event.is_set():
                break
        with self._frame_lock:
            return None, self._frame_seq, self._frame_ts

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _mark_disconnected(self) -> None:
        with self._frame_lock:
            self._connected = False
            self._latest_frame = None
            self._latest_metadata = None
        logger.warning("Camera %s marked as disconnected", self._device_id)

    def _try_reconnect(self) -> np.ndarray | None:
        """Attempt reconnect after cooldown. Returns a frame on success, else None.

        If the original device path no longer exists (USB renumbering after
        physical disconnect/reconnect), scans all video devices by the V4L2
        device name recorded on first connection.
        """
        if not self._lifecycle_lock.acquire(blocking=False):
            return None
        try:
            if self._connected:
                with self._frame_lock:
                    return (
                        self._latest_frame.copy()
                        if self._latest_frame is not None
                        and (not self._fresh_after or self._frame_ts > self._fresh_after)
                        else None
                    )
            return self._reconnect_locked()
        finally:
            self._lifecycle_lock.release()

    def _reconnect_locked(self) -> np.ndarray | None:
        # Cheap absence probes avoid OpenCV's warnings while the kernel has no
        # usable node. Keep an arrival credit while an old native reader exits.
        if self._reader_thread is not None and self._reader_thread.is_alive():
            return None
        numbered_device = isinstance(self._device_id, int) or (
            isinstance(self._device_id, str)
            and self._device_id.startswith("/dev/video")
            and self._device_id[len("/dev/video") :].isdigit()
        )
        if self._configured_path_missing() and not numbered_device:
            return None
        now = time.monotonic()
        if not self._arrival_pending and now - self._last_reconnect_attempt < self.RECONNECT_COOLDOWN:
            return None

        self._arrival_pending = False
        self._last_reconnect_attempt = now
        logger.info("Attempting to reconnect camera %s ...", self._device_id)

        # Try the original device path first
        if self.open():
            logger.info("Camera %s reconnected", self._device_id)
            return self.read_frame()

        # Original path failed — scan by device name (handles USB renumbering)
        if self._camera_name and numbered_device:
            new_id = _find_device_by_name(self._camera_name, self._device_id)
            if new_id is not None:
                logger.info(
                    "Camera %r found at new device /dev/video%d (was %s)",
                    self._camera_name,
                    new_id,
                    self._device_id,
                )
                self._device_id = new_id
                self._capture_arg = _device_to_capture_arg(new_id)
                if self.open():
                    logger.info("Camera reconnected at /dev/video%d", new_id)
                    return self.read_frame()

        logger.warning("Camera %s reconnect failed, will retry in %.0fs", self._device_id, self.RECONNECT_COOLDOWN)
        return None

    # ------------------------------------------------------------------
    # Static utilities
    # ------------------------------------------------------------------

    @staticmethod
    def detect_cameras(max_id: int = 4) -> list[int]:
        """Probe /dev/video0..max_id to find available cameras."""
        available: list[int] = []
        for dev_id in range(max_id + 1):
            cap = cv2.VideoCapture(_device_to_capture_arg(dev_id))
            if cap.isOpened():
                available.append(dev_id)
            cap.release()
        logger.info("Detected cameras: %s", available)
        return available

    # ------------------------------------------------------------------
    # Context manager support
    # ------------------------------------------------------------------

    def __enter__(self) -> CameraManager:
        self.open()
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __repr__(self) -> str:
        status = "connected" if self.is_connected else "disconnected"
        return f"CameraManager(device_id={self._device_id}, {status})"
