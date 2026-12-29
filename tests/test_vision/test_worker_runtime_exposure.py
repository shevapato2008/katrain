"""Runtime dual-stream exposure wiring tests for InProcessAdapter & VisionService."""

from __future__ import annotations

import hashlib
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from katrain.vision.auto_exposure import BrightnessStats, compute_ambient_proxy
from katrain.vision.camera import (
    CAMERA_AUTO_EXPOSURE_MANUAL,
    CAMERA_AUTO_EXPOSURE_ON,
    FrameMetadata,
)
from katrain.vision.config_service import VisionServiceConfig
from katrain.vision.ipc import CommandType, ReferenceTargetKey, WorkerCommand
from katrain.vision.runtime_exposure import (
    BASELINE_EXPOSURE,
    RUNTIME_ENTER_FRAMES,
    UVC_SETTLE_FRAMES,
)
from katrain.vision.service import VisionService
from katrain.vision.sync import SyncState
from katrain.vision.worker_inprocess import InProcessAdapter, _LocalWindow, _ReferenceAttempt


def _solid_frame(val: int, shape: tuple[int, int, int] = (200, 200, 3)) -> np.ndarray:
    return np.full(shape, val, dtype=np.uint8)


def _drain_events(adapter: InProcessAdapter) -> list:
    events = []
    while True:
        ev = adapter.get_event()
        if ev is None:
            break
        events.append(ev)
    return events


class _ScriptedCamera:
    """Deterministic fake camera with explicit FrameMetadata & control generation tracking."""

    def __init__(
        self,
        frames: list[tuple[np.ndarray, FrameMetadata]] | None = None,
        *,
        auto_apply: bool = True,
        initial_ae: float = CAMERA_AUTO_EXPOSURE_ON,
        initial_exp: float | None = None,
        controls_effective: bool | None = True,
    ) -> None:
        self.is_connected = True
        self._frames = list(frames or [])
        self._idx = 0
        self._seq = 0
        self._stream_gen = 1
        self._req_gen = 1
        self._app_gen: int | None = 1
        self._ae: float | None = initial_ae
        self._exp: float | None = initial_exp
        self._controls_effective = controls_effective
        self._auto_apply = auto_apply
        self.control_calls: list[dict] = []
        self.frame_provider = None

    @property
    def controls_effective(self) -> bool | None:
        return self._controls_effective

    def request_controls(self, *, exposure: float | None = None, auto_exposure: float | None = None) -> int:
        self._req_gen += 1
        self.control_calls.append({"exposure": exposure, "auto_exposure": auto_exposure, "gen": self._req_gen})
        if self._auto_apply:
            self._app_gen = self._req_gen
            if auto_exposure is not None:
                self._ae = float(auto_exposure)
            if exposure is not None:
                self._exp = float(exposure)
            elif auto_exposure == CAMERA_AUTO_EXPOSURE_ON:
                self._exp = None
        return self._req_gen

    def apply_pending(
        self, *, effective: bool = True, exposure: float | None = None, auto_exposure: float | None = None
    ):
        self._app_gen = self._req_gen
        self._controls_effective = effective
        if auto_exposure is not None:
            self._ae = float(auto_exposure)
        if exposure is not None:
            self._exp = float(exposure)
        elif auto_exposure == CAMERA_AUTO_EXPOSURE_ON:
            self._exp = None

    def read_frame_with_metadata(self):
        if self.frame_provider is not None:
            return self.frame_provider(self)
        if self._idx < len(self._frames):
            frame, meta = self._frames[self._idx]
            self._idx += 1
            return frame, meta
        self._seq += 1
        meta = FrameMetadata(
            stream_generation=self._stream_gen,
            frame_seq=self._seq,
            camera_read_monotonic=time.monotonic() + self._seq * 0.01,
            controls_requested_generation=self._req_gen,
            controls_applied_generation=self._app_gen,
            controls_effective=self._controls_effective,
            controls_completed_at=0.5,
            ownership_known=True,
            explicit_exposure=self._exp,
            explicit_auto_exposure=self._ae,
        )
        return _solid_frame(140), meta

    def read_frame_identified(self):
        frame, meta = self.read_frame_with_metadata()
        return frame, meta.frame_seq, meta.camera_read_monotonic


def _make_adapter(camera, config: dict | None = None) -> InProcessAdapter:
    cfg = {
        "model_path": "dummy.onnx",
        "capture_fps": 100000,
        "frame_average": 2,
        "auto_exposure": "hardware",
        "reference_check": "on",
    }
    if config:
        cfg.update(config)
    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        adapter = InProcessAdapter(cfg, camera=camera)
    adapter._detector = MagicMock()
    adapter._detector.detect.return_value = []
    adapter._warp_frame = lambda img: (img, True)
    return adapter


def _run_loop_n(adapter: InProcessAdapter, n_iterations: int) -> list[str]:
    reasons: list[str] = []
    orig_pub = adapter._publish_status
    count = [0]

    def spy_pub(board):
        orig_pub(board)
        reasons.append(adapter._frame_unusable_reason)
        count[0] += 1
        if count[0] >= n_iterations:
            adapter._running = False

    adapter._publish_status = spy_pub
    adapter._running = True
    adapter._loop()
    adapter._publish_status = orig_pub
    return reasons


def test_vision_service_seed_runtime_exposure_gates_worker_and_auto_exposure_off():
    cfg_hw = VisionServiceConfig(enabled=True, auto_exposure="hardware")
    svc = VisionService(cfg_hw)
    assert svc.seed_runtime_exposure(50.0) is False  # worker not started

    fake_worker = MagicMock()
    svc._worker = fake_worker
    assert svc.seed_runtime_exposure(50.0) is True
    fake_worker.send_command.assert_called_once()
    cmd = fake_worker.send_command.call_args[0][0]
    assert cmd.action == CommandType.SEED_RUNTIME_EXPOSURE
    assert cmd.data == {"exposure": 50.0}

    cfg_off = VisionServiceConfig(enabled=True, auto_exposure="off")
    svc_off = VisionService(cfg_off)
    svc_off._worker = MagicMock()
    assert svc_off.seed_runtime_exposure(50.0) is False
    svc_off._worker.send_command.assert_not_called()


def test_auto_exposure_off_disables_runtime_suppressor():
    cam = _ScriptedCamera()
    adapter = _make_adapter(cam, {"auto_exposure": "off"})
    assert adapter._runtime_exposure is None

    adapter._bound = True
    adapter.send_command(WorkerCommand(CommandType.SEED_RUNTIME_EXPOSURE, {"exposure": 50.0}))
    seq = [0]

    def bright_frames(c):
        seq[0] += 1
        meta = FrameMetadata(1, seq[0], float(seq[0]), c._req_gen, c._app_gen, True, 0.5, True, False, None, 3.0)
        return _solid_frame(240), meta

    cam.frame_provider = bright_frames
    _run_loop_n(adapter, 5)
    assert cam.control_calls == []
    assert not hasattr(adapter, "_last_camera_metadata")


def test_idle_camera_never_runs_runtime_suppressor():
    cam = _ScriptedCamera()
    adapter = _make_adapter(cam)
    assert adapter.needs_frames() is False
    assert adapter._runtime_exposure is not None

    read_calls = [0]
    orig_read = cam.read_frame_with_metadata

    def spy_read():
        read_calls[0] += 1
        return orig_read()

    cam.read_frame_with_metadata = spy_read
    observe_spy = MagicMock(wraps=adapter._runtime_exposure.observe)
    adapter._runtime_exposure.observe = observe_spy

    with patch("katrain.vision.worker_inprocess.IDLE_POLL_S", 0.0):
        _run_loop_n(adapter, 3)

    assert read_calls[0] == 0
    observe_spy.assert_not_called()
    assert cam.control_calls == []


def test_overexposure_settles_before_motion_and_invalidates_reference_and_averager():
    cam = _ScriptedCamera(auto_apply=True)
    adapter = _make_adapter(cam)
    adapter._bound = True
    adapter._geometry = SimpleNamespace(points=np.zeros((19, 19, 2), dtype=float))

    # Pre-populate reference, reference attempt, averager, motion filter, last_raw
    adapter._reference = MagicMock()
    target = ReferenceTargetKey("n", "g", 1, 1, None, "d")
    adapter._reference_target = target
    adapter._reference_attempt = _ReferenceAttempt(target=target, spent=2, not_before=999999.0)
    adapter._averager.add(_solid_frame(140))
    adapter._last_raw = _solid_frame(140)

    motion_calls = [0]
    glow_calls = [0]

    def spy_motion(frame):
        motion_calls[0] += 1
        return True

    def spy_glow(frame, metadata=None):
        glow_calls[0] += 1

    adapter._motion_is_stable = spy_motion
    adapter._measure_pending_glow = spy_glow

    seq = [0]

    def frames(c):
        seq[0] += 1
        # Frames 1..3 overexposed (240); frames 4..7 normal (140) after step-down
        val = 240 if c._exp is None else 140
        meta = FrameMetadata(
            stream_generation=1,
            frame_seq=seq[0],
            camera_read_monotonic=float(seq[0]),
            controls_requested_generation=c._req_gen,
            controls_applied_generation=c._app_gen,
            controls_effective=True,
            controls_completed_at=0.5,
            ownership_known=True,
            explicit_exposure=c._exp,
            explicit_auto_exposure=c._ae,
        )
        return _solid_frame(val), meta

    cam.frame_provider = frames

    # Run 3 frames -> triggers set_manual(100.0) on frame 3
    reasons_enter = _run_loop_n(adapter, RUNTIME_ENTER_FRAMES)
    assert len(cam.control_calls) == 1
    assert cam.control_calls[0]["auto_exposure"] == CAMERA_AUTO_EXPOSURE_MANUAL
    assert cam.control_calls[0]["exposure"] == 100.0
    assert adapter._reference is None
    assert adapter._reference_reason == "runtime_exposure"
    assert len(adapter._averager._frames) == 0
    assert adapter._last_raw is None
    assert adapter._reference_attempt.spent == 0
    assert adapter._reference_attempt.not_before == 0.0
    assert reasons_enter[-1] == "exposure_settling"

    # Arm a pending glow to verify settling runs BEFORE _motion_is_stable & _measure_pending_glow
    adapter._glow_pending = {(3, 3)}
    adapter._glow_wait = 0
    motion_before = motion_calls[0]
    glow_before = glow_calls[0]

    reasons_settle = _run_loop_n(adapter, UVC_SETTLE_FRAMES)
    assert reasons_settle == ["exposure_settling"] * UVC_SETTLE_FRAMES
    assert motion_calls[0] == motion_before  # never called during UVC_SETTLE_FRAMES
    assert glow_calls[0] == glow_before  # never called during UVC_SETTLE_FRAMES
    assert adapter._last_raw is None

    # Next frame (post-settle) runs motion and glow normally
    _run_loop_n(adapter, 1)
    assert motion_calls[0] == motion_before + 1
    assert glow_calls[0] == glow_before + 1
    assert not hasattr(adapter, "_last_camera_metadata")


def test_inflight_stale_metadata_does_not_cancel_pending_step_and_reconnect_clears_inactive_latch():
    cam = _ScriptedCamera(auto_apply=False)
    adapter = _make_adapter(cam)
    adapter._bound = True
    adapter._motion_is_stable = lambda _f: True

    seq = [0]

    # 1) Feed 3 overexposed frames -> requests manual 100.0 (gen=2), NOT applied yet (app_gen=1)
    def bright_stale(c):
        seq[0] += 1
        meta = FrameMetadata(
            stream_generation=c._stream_gen,
            frame_seq=seq[0],
            camera_read_monotonic=float(seq[0]),
            controls_requested_generation=c._req_gen,
            controls_applied_generation=c._app_gen,
            controls_effective=c._controls_effective,
            controls_completed_at=0.5,
            ownership_known=True,
            explicit_exposure=c._exp,
            explicit_auto_exposure=c._ae,
        )
        return _solid_frame(240), meta

    cam.frame_provider = bright_stale
    _run_loop_n(adapter, RUNTIME_ENTER_FRAMES)
    assert adapter._runtime_exposure.is_suppressed is True
    assert adapter._exposure_pending_gen == 2

    # 2) In-flight stale HW-AE frame (req_gen=2, app_gen=1) must NOT cancel/reset suppressor
    reasons = _run_loop_n(adapter, 2)
    assert reasons == ["exposure_settling", "exposure_settling"]
    assert adapter._runtime_exposure.is_suppressed is True
    assert adapter._exposure_pending_gen == 2
    assert adapter._exposure_settle_frames == UVC_SETTLE_FRAMES  # still waiting for apply

    # 3) Apply fails -> latches inactive_latched
    cam.apply_pending(effective=False, auto_exposure=CAMERA_AUTO_EXPOSURE_ON, exposure=None)
    _run_loop_n(adapter, 1)
    assert adapter._runtime_exposure.inactive_latched is True
    assert adapter._runtime_exposure.is_suppressed is False

    # 4) USB reconnect (stream_generation changes 1 -> 2) with auto_then_lock (explicit_exposure=None)
    #    clears inactive_latched and does NOT call seed_suppressed(None)
    cam._stream_gen = 2
    cam._req_gen = 3
    cam._app_gen = 3
    cam._controls_effective = True
    cam._ae = CAMERA_AUTO_EXPOSURE_MANUAL
    cam._exp = None  # auto_then_lock

    def normal_frame(c):
        seq[0] += 1
        meta = FrameMetadata(
            stream_generation=c._stream_gen,
            frame_seq=seq[0],
            camera_read_monotonic=float(seq[0]),
            controls_requested_generation=c._req_gen,
            controls_applied_generation=c._app_gen,
            controls_effective=True,
            controls_completed_at=0.5,
            ownership_known=True,
            explicit_exposure=c._exp,
            explicit_auto_exposure=c._ae,
        )
        return _solid_frame(140), meta

    cam.frame_provider = normal_frame
    _run_loop_n(adapter, 1)
    assert adapter._runtime_exposure.inactive_latched is False
    assert adapter._runtime_exposure.is_suppressed is False
    assert adapter._runtime_exposure.current_exposure is None

    # 5) Confirmed manual exposure 50.0 on reconnect/wakeup adopts seed_suppressed(50.0)
    cam._exp = 50.0
    _run_loop_n(adapter, 1)
    assert adapter._runtime_exposure.is_suppressed is True
    assert adapter._runtime_exposure.current_exposure == 50.0


def test_ambient_update_emits_on_first_post_settle_frame_not_stale_trigger_frame():
    cam = _ScriptedCamera(auto_apply=True)
    adapter = _make_adapter(cam)
    adapter._bound = True
    adapter._motion_is_stable = lambda _f: True

    # Seed from calibration handoff -> must NOT emit until after UVC_SETTLE_FRAMES
    cam._ae = CAMERA_AUTO_EXPOSURE_MANUAL
    cam._exp = 50.0
    adapter.send_command(WorkerCommand(CommandType.SEED_RUNTIME_EXPOSURE, {"exposure": 50.0}))

    seq = [0]

    def frames(c):
        seq[0] += 1
        meta = FrameMetadata(
            stream_generation=1,
            frame_seq=seq[0],
            camera_read_monotonic=float(seq[0]),
            controls_requested_generation=c._req_gen,
            controls_applied_generation=c._app_gen,
            controls_effective=True,
            controls_completed_at=0.5,
            ownership_known=True,
            explicit_exposure=c._exp,
            explicit_auto_exposure=c._ae,
        )
        return _solid_frame(150), meta

    cam.frame_provider = frames

    # During settle frames: no ambient_update emitted yet
    _run_loop_n(adapter, UVC_SETTLE_FRAMES)
    ambient_events = [e for e in _drain_events(adapter) if isinstance(e, dict) and e.get("type") == "ambient_update"]
    assert ambient_events == []

    # First post-settle metered frame emits ambient_update with confirmed explicit_exposure=50.0
    _run_loop_n(adapter, 1)
    ambient_events = [e for e in _drain_events(adapter) if isinstance(e, dict) and e.get("type") == "ambient_update"]
    assert len(ambient_events) == 1
    data = ambient_events[0]["data"]
    assert data["suppression_active"] is True
    assert data["explicit_exposure"] == 50.0
    assert data["ambient_proxy"] == pytest.approx(
        compute_ambient_proxy(150.0, 50.0, baseline_exposure=BASELINE_EXPOSURE)
    )

    # Subsequent steady frame does NOT re-emit ambient_update
    _run_loop_n(adapter, 1)
    ambient_events = [e for e in _drain_events(adapter) if isinstance(e, dict) and e.get("type") == "ambient_update"]
    assert ambient_events == []

    # Idle teardown (UNBIND) emits suppression_active=False immediately
    adapter.send_command(WorkerCommand(CommandType.UNBIND))
    adapter._drain_commands()
    ambient_events = [e for e in _drain_events(adapter) if isinstance(e, dict) and e.get("type") == "ambient_update"]
    assert len(ambient_events) == 1
    assert ambient_events[0]["data"] == {
        "ambient_proxy": None,
        "explicit_exposure": None,
        "suppression_active": False,
    }


def test_set_monitor_false_and_set_game_over_true_release_manual_exposure_with_strict_mock_camera():
    # 1) Strict mock camera without request_controls (like test_vision_idle.py:145)
    strict_cam = MagicMock(spec=["is_connected", "read_frame"])
    strict_cam.is_connected = True
    adapter = _make_adapter(strict_cam)

    adapter.send_command(WorkerCommand(CommandType.BIND, {"binding_epoch": 4}))
    adapter.send_command(WorkerCommand(CommandType.SEED_RUNTIME_EXPOSURE, {"exposure": 50.0}))
    adapter._drain_commands()
    assert adapter._runtime_exposure.is_suppressed is True

    adapter.send_command(WorkerCommand(CommandType.SET_GAME_OVER, {"ended": True, "binding_epoch": 4}))
    adapter._drain_commands()
    assert adapter.needs_frames() is False
    assert adapter._runtime_exposure.is_suppressed is False
    ambient = [e for e in _drain_events(adapter) if isinstance(e, dict) and e.get("type") == "ambient_update"]
    assert len(ambient) == 1 and ambient[0]["data"]["suppression_active"] is False

    # 2) Real-shaped camera: SET_MONITOR(False) releases manual exposure and sends HW AE
    cam = _ScriptedCamera()
    adapter2 = _make_adapter(cam)
    adapter2.send_command(WorkerCommand(CommandType.SET_MONITOR, {"active": True}))
    adapter2.send_command(WorkerCommand(CommandType.SEED_RUNTIME_EXPOSURE, {"exposure": 25.0}))
    adapter2._drain_commands()
    assert adapter2._runtime_exposure.is_suppressed is True

    adapter2.send_command(WorkerCommand(CommandType.SET_MONITOR, {"active": False}))
    adapter2._drain_commands()
    assert adapter2.needs_frames() is False
    assert adapter2._runtime_exposure.is_suppressed is False
    assert cam.control_calls[-1]["auto_exposure"] == CAMERA_AUTO_EXPOSURE_ON
    ambient2 = [e for e in _drain_events(adapter2) if isinstance(e, dict) and e.get("type") == "ambient_update"]
    assert len(ambient2) == 1 and ambient2[0]["data"]["suppression_active"] is False

    # 3) Post-calibration SEED_RUNTIME_EXPOSURE survives idle _loop() polling before BIND
    cam3 = _ScriptedCamera()
    adapter3 = _make_adapter(cam3)
    adapter3.send_command(WorkerCommand(CommandType.SEED_RUNTIME_EXPOSURE, {"exposure": 50.0}))
    adapter3._drain_commands()
    assert adapter3.needs_frames() is False
    with patch("katrain.vision.worker_inprocess.IDLE_POLL_S", 0.0):
        _run_loop_n(adapter3, 2)
    assert adapter3._runtime_exposure.is_suppressed is True
    assert adapter3._runtime_exposure.current_exposure == 50.0
    assert cam3.control_calls == []


def test_local_confirmation_observes_between_turns_and_rearms_bootstrap_without_dropping_pose_lock():
    cam = _ScriptedCamera(auto_apply=True)
    adapter = _make_adapter(cam)
    adapter._motion_is_stable = lambda _f: True
    adapter._geometry = SimpleNamespace(points=np.zeros((19, 19, 2), dtype=float))
    adapter._bound = True
    adapter._local_confirmation_mode = True
    adapter._local_confirmation_session_id = "sess-1"
    adapter._local_bootstrap_state = "ready"
    adapter._reference = MagicMock()
    target = ReferenceTargetKey("n", "g", 1, 1, None, "d")
    adapter._reference_target = target
    adapter._reference_attempt = _ReferenceAttempt(
        target=target, spent=2, not_before=999999.0, failed_stream=1, failed_seq=42
    )
    adapter._sync.bind()
    adapter._sync.confirm_pose_lock()
    assert adapter._sync.state == SyncState.SYNCED

    # Deferral guard checks:
    # (a) bare MagicMock _move_detector must NOT defer (about_to_confirm is not True)
    orig_md = adapter._move_detector
    adapter._move_detector = MagicMock()
    adapter._move_detector.detect_new_move.return_value = None
    seq = [0]

    def bright_frame(c):
        seq[0] += 1
        meta = FrameMetadata(
            stream_generation=1,
            frame_seq=seq[0],
            camera_read_monotonic=time.monotonic() + seq[0],
            controls_requested_generation=c._req_gen,
            controls_applied_generation=c._app_gen,
            controls_effective=True,
            controls_completed_at=0.5,
            ownership_known=True,
            explicit_exposure=c._exp,
            explicit_auto_exposure=c._ae,
        )
        return _solid_frame(240), meta

    cam.frame_provider = bright_frame

    # (b) With active _local_window, exposure step is deferred
    adapter._local_window = _LocalWindow(
        token="tok",
        opened_monotonic=0.0,
        deadline_monotonic=time.monotonic() + 60.0,
        expected_node_id=None,
        expected_color=1,
        geometry=adapter._geometry,
    )
    _run_loop_n(adapter, RUNTIME_ENTER_FRAMES + 1)
    assert cam.control_calls == []
    adapter._local_window = None

    # (c) With about_to_confirm = True explicitly, exposure step is deferred
    adapter._move_detector.about_to_confirm = True
    _run_loop_n(adapter, RUNTIME_ENTER_FRAMES + 1)
    assert cam.control_calls == []

    # (d) With bare MagicMock (resetting about_to_confirm to a fresh MagicMock), NOT deferred -> observes between turns!
    adapter._move_detector = MagicMock()
    adapter._move_detector.detect_new_move.return_value = None
    _run_loop_n(adapter, RUNTIME_ENTER_FRAMES)
    assert len(cam.control_calls) == 1
    assert cam.control_calls[0]["exposure"] == 100.0
    assert adapter._local_bootstrap_state == "bootstrap"
    assert adapter._local_exposure_rebootstrap is True
    assert adapter._reference is None
    assert adapter._reference_attempt.spent == 0
    assert adapter._reference_attempt.not_before == 0.0
    assert adapter._reference_attempt.failed_stream is None
    assert adapter._reference_attempt.failed_seq == -1

    # Status preserves pose_lock_status = "locked" while local_confirmation_ready = False
    status = adapter.get_status()
    assert status.pose_lock_status == "locked"
    assert status.local_confirmation_ready is False
    assert status.local_confirmation_bootstrap_state == "bootstrap"

    # If the 8s deadline expires without recapture -> transitions to "unavailable" and drops pose lock
    adapter._expire_local_activity(adapter._local_bootstrap_deadline + 0.1)
    assert adapter._local_bootstrap_state == "unavailable"
    assert adapter._local_exposure_rebootstrap is False
    adapter._publish_status(None)
    status_after = adapter.get_status()
    assert status_after.pose_lock_status == "unlocked"
    assert status_after.local_confirmation_ready is False
    adapter._move_detector = orig_md


def test_mock_camera_without_int_controls_generation_does_not_raise_typeerror():
    cam = MagicMock()
    cam.is_connected = True
    # request_controls returns a MagicMock (not int), metadata has MagicMock controls_applied_generation
    seq = [0]

    def read_meta():
        seq[0] += 1
        meta = MagicMock()
        meta.stream_generation = 1
        meta.frame_seq = seq[0]
        meta.camera_read_monotonic = float(seq[0])
        meta.ownership_known = False
        meta.controls_effective = None
        return _solid_frame(240), meta

    cam.read_frame_with_metadata.side_effect = read_meta
    adapter = _make_adapter(cam)
    adapter._bound = True
    adapter._motion_is_stable = lambda _f: True

    # Must not raise TypeError during enter + settle + post-settle
    _run_loop_n(adapter, RUNTIME_ENTER_FRAMES + UVC_SETTLE_FRAMES + 2)
    assert cam.request_controls.call_count >= 1


def test_led_glow_and_ambient_update_emit_ambient_proxy_only_for_confirmed_manual():
    from tests.test_vision.test_led_glow import DARK, _adapter as _glow_adapter, _glow_events, _lamp

    adapter = _glow_adapter()
    adapter._last_raw = DARK
    adapter._last_bstats = BrightnessStats(median=150.0, clip_frac=0.0, shadow_frac=0.0)
    adapter._runtime_exposure.seed_suppressed(50.0)

    # 1) Unconfirmed metadata (controls_effective=None) -> ambient_proxy is None
    unconfirmed = FrameMetadata(1, 1, 1.0, 2, 1, None, None, True, False, 50.0, CAMERA_AUTO_EXPOSURE_MANUAL)
    adapter._cmd_queue.put(WorkerCommand(CommandType.SET_LIT_POINTS, {"points": [[5, 7]]}))
    adapter._drain_commands()
    adapter._measure_pending_glow(_lamp(5, 7, 120), metadata=unconfirmed)
    [ev1] = _glow_events(adapter)
    assert ev1["ambient_proxy"] is None
    assert ev1["explicit_exposure"] is None
    assert ev1["suppression_active"] is False

    # 2) Hardware AE metadata -> ambient_proxy is None
    hw_ae = FrameMetadata(1, 2, 2.0, 2, 2, True, 0.5, True, False, None, CAMERA_AUTO_EXPOSURE_ON)
    adapter._cmd_queue.put(WorkerCommand(CommandType.SET_LIT_POINTS, {"points": [[6, 8]]}))
    adapter._drain_commands()
    adapter._measure_pending_glow(_lamp(6, 8, 120), metadata=hw_ae)
    [ev2] = _glow_events(adapter)
    assert ev2["ambient_proxy"] is None
    assert ev2["explicit_exposure"] is None
    assert ev2["suppression_active"] is False

    # 3) Confirmed manual metadata -> ambient_proxy populated
    confirmed_manual = FrameMetadata(1, 3, 3.0, 2, 2, True, 0.5, True, False, 50.0, CAMERA_AUTO_EXPOSURE_MANUAL)
    adapter._cmd_queue.put(WorkerCommand(CommandType.SET_LIT_POINTS, {"points": [[7, 9]]}))
    adapter._drain_commands()
    adapter._measure_pending_glow(_lamp(7, 9, 120), metadata=confirmed_manual)
    [ev3] = _glow_events(adapter)
    assert ev3["suppression_active"] is True
    assert ev3["explicit_exposure"] == 50.0
    assert ev3["ambient_proxy"] == pytest.approx(
        compute_ambient_proxy(150.0, 50.0, baseline_exposure=BASELINE_EXPOSURE)
    )
