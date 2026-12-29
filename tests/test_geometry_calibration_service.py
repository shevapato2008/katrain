import logging
import cv2
import re
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from katrain.vision.calibration_stability import CalibrationStabilityGate, find_visible_grid
from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL
from katrain.vision.exposure_suppression import ExposureMetrics
from katrain.vision.led_geometry_calibrator import (
    FIVE_POINT_ANCHORS,
    CalibrationInterrupted,
    CalibrationResult,
    FivePointLedGeometryCalibrator,
    check_frame_exposure,
)
from katrain.web.core import geometry_calibration_service as calibration_module
from katrain.web.core.geometry_calibration_service import (
    CAMERA_AUTO_EXPOSURE_OFF,
    CAMERA_AUTO_EXPOSURE_ON,
    CalibrationBusy,
    CalibrationCancelled,
    GeometryCalibrationService,
)
from tests.test_geometry_lock import _synth
from tests.test_relock import BUMP, DST, IMG_QUAD, _lock, _outer_M


class FakeLed:
    def __init__(self):
        self.clear_calls = 0

    def clear(self, *, strict=False):
        self.clear_calls += 1
        return {"ok": True, "shown_at": 1.0, "errors": []}

    def is_connected(self):
        return True

    def is_board_connected(self):
        return True


class FakeCapture:
    def is_connected(self):
        return True


def test_usb_gate_covers_calibration_worker_and_resume(tmp_path):
    from katrain.vision.hardware_recovery_gate import HardwareRecoveryGate

    gate = HardwareRecoveryGate()
    entered, finish = threading.Event(), threading.Event()

    def resume():
        assert gate.try_recovery() is None

    service = GeometryCalibrationService(
        led=FakeLed(), capture=FakeCapture(), save_path=tmp_path / "g.npz", recovery_gate=gate, on_resume=resume
    )

    def run():
        entered.set()
        assert finish.wait(2)
        resume()

    service._run = run
    try:
        service.start(trigger="manual", empty_confirmed=True)
        assert entered.wait(1)
        assert gate.try_recovery() is None
        finish.set()
        assert service.wait(2)
        recovery = gate.try_recovery()
        assert recovery is not None
        recovery.close()
    finally:
        finish.set()
        service.stop()


@pytest.mark.parametrize("operation", ["start", "preflight", "confirm_existing", "relocate"])
def test_usb_recovery_atomically_refuses_geometry_operations(tmp_path, operation):
    from katrain.vision.hardware_recovery_gate import HardwareRecoveryGate

    gate = HardwareRecoveryGate()
    service = GeometryCalibrationService(
        led=FakeLed(), capture=FakeCapture(), save_path=tmp_path / "g.npz", recovery_gate=gate
    )
    with gate.try_recovery():
        with pytest.raises(CalibrationBusy):
            getattr(service, operation)(
                **({"trigger": "manual", "empty_confirmed": True} if operation == "start" else {})
            )
    service.stop()


def test_thread_start_failure_releases_hardware_use(tmp_path, monkeypatch):
    from katrain.vision.hardware_recovery_gate import HardwareRecoveryGate

    gate = HardwareRecoveryGate()
    service = GeometryCalibrationService(
        led=FakeLed(), capture=FakeCapture(), save_path=tmp_path / "g.npz", recovery_gate=gate
    )
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("start failed")))
    with pytest.raises(RuntimeError, match="start failed"):
        service.start(trigger="manual", empty_confirmed=True)
    recovery = gate.try_recovery()
    assert recovery is not None
    recovery.close()
    service.stop()


@pytest.mark.parametrize("board_connected", [True, False, None])
def test_calibration_status_led_uses_board_a_cache(tmp_path, board_connected):
    led = FakeLed()
    led.is_board_connected = lambda: board_connected
    service = GeometryCalibrationService(led=led, capture=FakeCapture(), save_path=tmp_path / "g.npz")
    assert service.status()["capabilities"]["led_ready"] is board_connected


class FreshFakeCapture(FakeCapture):
    def __init__(self, connected=True):
        self.connected = connected
        self.grab_calls = 0

    def is_connected(self):
        return self.connected

    def grab_fresh(self, settle_ms=0.0):
        self.grab_calls += 1
        return np.zeros((32, 32, 3), np.uint8), self.grab_calls, 1.0


class ResultCalibrator:
    def __init__(self, result, **_kwargs):
        self.result = result

    def calibrate(self):
        return self.result


class RecordingCalibrator:
    """Records 'calibrate' into a shared list so tests can assert ordering
    relative to the on_suspend/on_resume vision hooks."""

    def __init__(self, result, events, **_kwargs):
        self.result = result
        self.events = events

    def calibrate(self):
        self.events.append("calibrate")
        return self.result


class FakeDrift:
    def __init__(self, degraded, shift_cells=0.5, response=0.9):
        self.degraded = degraded
        self.shift_cells = shift_cells
        self.response = response


def test_preflight_requires_new_stable_evidence_without_changing_geometry(tmp_path):
    from katrain.vision.geometry_drift import GeometryDriftMonitor

    frame = np.random.default_rng(12).integers(0, 255, (96, 96, 3), dtype=np.uint8)

    class Capture(FakeCapture):
        def __init__(self):
            self.seq = 0

        def grab_fresh(self, **kwargs):
            self.seq += 1
            return frame.copy(), self.seq, time.monotonic()

    capture, led = Capture(), FakeLed()
    service = GeometryCalibrationService(led=led, capture=capture, save_path=tmp_path / "g.npz")
    service.current_lock = object()
    service._drift_monitor = GeometryDriftMonitor(frame, cell_spacing_px=20)
    service._status.update(phase="ready", session_calibrated=True)
    result = service.preflight()
    assert result["ready"] is True
    assert capture.seq >= 4  # MotionFilter's first image is only its baseline.
    assert service.status()["geometry_revision"] == 0
    assert led.clear_calls == 0
    assert not (tmp_path / "g.npz").exists()
    service.stop()


@pytest.mark.parametrize("shifted", [False, True])
@pytest.mark.parametrize("duplicate", ["seq", "timestamp"])
def test_preflight_duplicate_frame_breaks_consecutive_evidence(tmp_path, shifted, duplicate):
    import cv2
    from katrain.vision.geometry_drift import GeometryDriftMonitor

    reference = np.random.default_rng(20).integers(0, 255, (96, 96, 3), dtype=np.uint8)
    image = cv2.warpAffine(reference, np.float32([[1, 0, 8], [0, 1, 0]]), (96, 96)) if shifted else reference

    class Capture(FakeCapture):
        def __init__(self):
            self.index = 0
            self.last_ts = None

        def grab_fresh(self, **kwargs):
            self.index += 1
            if self.index > 5:
                return None, self.index, time.monotonic()
            seq = 3 if duplicate == "seq" and self.index == 4 else self.index
            ts = self.last_ts if duplicate == "timestamp" and self.index == 4 else time.monotonic()
            self.last_ts = ts
            return image.copy(), seq, ts

    service = GeometryCalibrationService(led=FakeLed(), capture=Capture(), save_path=tmp_path / "g.npz")
    service.current_lock = object()
    service._drift_monitor = GeometryDriftMonitor(reference, cell_spacing_px=20)
    service._status.update(phase="ready", session_calibrated=True)
    result = service.preflight()
    assert result["ready"] is False
    assert service.status()["phase"] == "ready"
    service.stop()


@pytest.mark.parametrize("shifted", [False, True])
def test_preflight_does_not_publish_after_slow_monitor_update_crosses_deadline(tmp_path, shifted):
    import cv2
    from katrain.vision.geometry_drift import GeometryDriftMonitor

    reference = np.random.default_rng(21).integers(0, 255, (96, 96, 3), dtype=np.uint8)
    image = cv2.warpAffine(reference, np.float32([[1, 0, 8], [0, 1, 0]]), (96, 96)) if shifted else reference

    class Capture(FakeCapture):
        def __init__(self):
            self.seq = 0

        def grab_fresh(self, **kwargs):
            self.seq += 1
            return image.copy(), self.seq, time.monotonic()

    service = GeometryCalibrationService(led=FakeLed(), capture=Capture(), save_path=tmp_path / "g.npz")
    service.current_lock = object()
    monitor = GeometryDriftMonitor(reference, cell_spacing_px=20)
    original_update = monitor.update
    calls = 0

    def slow_third_update(frame):
        nonlocal calls
        calls += 1
        if calls == 3:
            time.sleep(0.08)
        return original_update(frame)

    monitor.update = slow_third_update
    service._drift_monitor = monitor
    service._status.update(phase="ready", session_calibrated=True)
    service.PREFLIGHT_TIMEOUT_S = 0.05
    result = service.preflight()
    assert result["ready"] is False
    assert service.status()["phase"] == "ready"
    service.stop()


def test_preflight_monitor_lock_wait_uses_remaining_budget(tmp_path):
    from katrain.vision.geometry_drift import GeometryDriftMonitor

    frame = np.random.default_rng(22).integers(0, 255, (96, 96, 3), dtype=np.uint8)
    second_frame = threading.Event()

    class Capture(FakeCapture):
        def __init__(self):
            self.seq = 0

        def grab_fresh(self, **kwargs):
            self.seq += 1
            if self.seq == 2:
                second_frame.set()
            return frame.copy(), self.seq, time.monotonic()

    service = GeometryCalibrationService(led=FakeLed(), capture=Capture(), save_path=tmp_path / "g.npz")
    service.current_lock = object()
    service._drift_monitor = GeometryDriftMonitor(frame, cell_spacing_px=20)
    service._status.update(phase="ready", session_calibrated=True)
    service.PREFLIGHT_TIMEOUT_S = 0.05
    result = {}
    service._monitor_update_lock.acquire()
    worker = threading.Thread(target=lambda: result.update(service.preflight()), daemon=True)
    worker.start()
    try:
        assert second_frame.wait(timeout=1)
        worker.join(timeout=0.15)
        assert not worker.is_alive(), "preflight waited past its deadline for the monitor lock"
        assert result["ready"] is False
    finally:
        service._monitor_update_lock.release()
        worker.join(timeout=1)
        service.stop()


def test_preflight_cleanup_cannot_turn_an_expired_result_ready(tmp_path):
    from katrain.vision.geometry_drift import GeometryDriftMonitor

    frame = np.random.default_rng(23).integers(0, 255, (96, 96, 3), dtype=np.uint8)
    trigger, acquired, release = threading.Event(), threading.Event(), threading.Event()

    class Capture(FakeCapture):
        def __init__(self):
            self.seq = 0

        def grab_fresh(self, **kwargs):
            self.seq += 1
            return frame.copy(), self.seq, time.monotonic()

    capture = Capture()
    service = GeometryCalibrationService(led=FakeLed(), capture=capture, save_path=tmp_path / "g.npz")
    service.current_lock = object()
    service._drift_monitor = GeometryDriftMonitor(frame, cell_spacing_px=20)
    service._status.update(phase="ready", session_calibrated=True)
    service.PREFLIGHT_TIMEOUT_S = 0.05
    original_ready = service._is_ready
    triggered = False

    def ready_then_hold_monitor(value):
        nonlocal triggered
        if capture.seq >= 4 and not triggered:
            triggered = True
            trigger.set()
            assert acquired.wait(timeout=1)
        return original_ready(value)

    def holder():
        trigger.wait(timeout=1)
        with service._monitor_update_lock:
            acquired.set()
            release.wait(timeout=1)

    service._is_ready = ready_then_hold_monitor
    worker = threading.Thread(target=holder, daemon=True)
    worker.start()
    try:
        result = service.preflight()
        assert triggered
        assert result["ready"] is False
        assert result["reason"] == "timeout"
    finally:
        release.set()
        worker.join(timeout=1)
        service.stop()


def test_preflight_confirms_real_drift_but_not_unknown_frames(tmp_path):
    import cv2
    from katrain.vision.geometry_drift import GeometryDriftMonitor

    frame = np.random.default_rng(13).integers(0, 255, (96, 96, 3), dtype=np.uint8)
    moved = cv2.warpAffine(frame, np.float32([[1, 0, 8], [0, 1, 0]]), (96, 96))

    class Capture(FakeCapture):
        def __init__(self, image):
            self.image, self.seq = image, 0

        def grab_fresh(self, **kwargs):
            self.seq += 1
            return self.image.copy(), self.seq, time.monotonic()

    for image, expected_phase in ((moved, "degraded"), (np.zeros_like(frame), "ready")):
        capture = Capture(image)
        service = GeometryCalibrationService(led=FakeLed(), capture=capture, save_path=tmp_path / "g.npz")
        service.current_lock = object()
        service._drift_monitor = GeometryDriftMonitor(frame, cell_spacing_px=20)
        service._status.update(phase="ready", session_calibrated=True)
        service.PREFLIGHT_TIMEOUT_S = 0.1
        result = service.preflight()
        assert result["ready"] is False
        assert service.status()["phase"] == expected_phase
        assert service.status()["error"] == ("board_moved" if expected_phase == "degraded" else None)
        service.stop()


@pytest.mark.parametrize("kind", ["stale", "motion", "missing"])
def test_preflight_does_not_accept_untrusted_camera_evidence(tmp_path, kind):
    from katrain.vision.geometry_drift import GeometryDriftMonitor

    reference = np.random.default_rng(15).integers(0, 255, (96, 96, 3), dtype=np.uint8)

    class Capture(FakeCapture):
        def __init__(self):
            self.seq = 0

        def grab_fresh(self, **kwargs):
            self.seq += 1
            if kind == "missing":
                return None, self.seq, time.monotonic()
            if kind == "stale":
                return reference.copy(), 1, 0.0
            image = np.random.default_rng(self.seq).integers(0, 255, reference.shape, dtype=np.uint8)
            return image, self.seq, time.monotonic()

    service = GeometryCalibrationService(led=FakeLed(), capture=Capture(), save_path=tmp_path / "g.npz")
    service.current_lock = object()
    service._drift_monitor = GeometryDriftMonitor(reference, cell_spacing_px=20)
    service._status.update(phase="ready", session_calibrated=True)
    service.PREFLIGHT_TIMEOUT_S = 0.05
    result = service.preflight()
    assert result["ready"] is False
    assert service.status()["phase"] == "ready"
    assert service.status()["error"] is None
    service.stop()


def test_preflight_blocks_other_geometry_operations_until_it_finishes(tmp_path):
    from katrain.vision.geometry_drift import GeometryDriftMonitor

    frame = np.random.default_rng(16).integers(0, 255, (96, 96, 3), dtype=np.uint8)
    entered, release = threading.Event(), threading.Event()

    class Capture(FakeCapture):
        def grab_fresh(self, **kwargs):
            entered.set()
            release.wait(timeout=1)
            return frame.copy(), 1, time.monotonic()

    service = GeometryCalibrationService(led=FakeLed(), capture=Capture(), save_path=tmp_path / "g.npz")
    service.current_lock = object()
    service._drift_monitor = GeometryDriftMonitor(frame, cell_spacing_px=20)
    service._status.update(phase="ready", session_calibrated=True)
    service.PREFLIGHT_TIMEOUT_S = 0.05
    worker = threading.Thread(target=service.preflight, daemon=True)
    worker.start()
    assert entered.wait(timeout=1)
    try:
        with pytest.raises(CalibrationBusy):
            service.start(trigger="manual", empty_confirmed=True)
        with pytest.raises(ValueError, match="preflight in progress"):
            service.confirm_existing()
    finally:
        release.set()
        worker.join(timeout=1)
        service.stop()


def test_success_atomically_promotes_new_lock(tmp_path):
    lock = _synth()
    promoted = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FakeCapture(),
        save_path=tmp_path / "geometry.npz",
        on_success=promoted.append,
        calibrator_factory=lambda **kwargs: ResultCalibrator(CalibrationResult(ok=True, lock=lock), **kwargs),
    )

    service.start(trigger="auto", empty_confirmed=True)
    service.wait(timeout=2)

    status = service.status()
    assert status["phase"] == "ready"
    assert status["stopped_phase"] is None
    assert status["session_calibrated"] is True
    assert promoted == [lock]
    assert (tmp_path / "geometry.npz").exists()


class _LogicalBoardCapture(FakeCapture):
    """Camera frames advance beyond the requested cutoff without wall-clock sleeps."""

    def __init__(self, frame):
        self.frame = frame
        self.seq = 0
        self.ts = 0.0
        self.samples = []
        self.status = lambda: {}

    def grab_fresh(self, *, after_ts=None, settle_ms=0.0, **_kwargs):
        cutoff = time.monotonic() if after_ts is None else after_ts
        self.seq += 1
        self.ts = max(self.ts, cutoff + settle_ms / 1000.0) + 0.001
        self.samples.append((self.status(), cutoff, settle_ms, self.seq, self.ts))
        return self.frame.copy(), self.seq, self.ts


class _LiveCallbackCalibrator:
    def __init__(self, *, exercise, anchor_observer, **_kwargs):
        self.exercise = exercise
        self.anchor_observer = anchor_observer

    def configure_live(self, *, before_capture, frame_guard, anchor_roi, on_lighting):
        self.before_capture = before_capture
        self.frame_guard = frame_guard
        self.anchor_roi = anchor_roi
        self.on_lighting = on_lighting

    def calibrate(self):
        self.exercise(self)
        return CalibrationResult(ok=False, reason="fixture_finished")


def _run_five_point_live_chain(tmp_path, scenario="stable", *, prior_lock=None):
    """Run the real service/gate/calibrator; replace only hardware and final publication."""
    from katrain.vision import calibration_stability

    folder = Path(__file__).parent / "data"
    board = cv2.imread(
        str(
            folder
            / (
                "rk3562_grid_reflection_20261029.png"
                if scenario == "reflection"
                else "rk3562_shadow_before_20261013.jpg" if scenario == "shadow" else "rk3562_empty_board_20261013.jpg"
            )
        )
    )
    # Hardware LED positions are independent of the grid detector being tested.
    physical_quad = (
        np.float32([[94, 34], [553, 33], [470, 325], [179, 325]])
        if scenario == "reflection"
        else find_visible_grid(board)
    )
    physical_h = cv2.getPerspectiveTransform(
        np.float32([[0, 0], [18, 0], [18, 18], [0, 18]]),
        physical_quad[[3, 0, 1, 2]],
    )
    hand = board.copy()
    cv2.ellipse(hand, (170, 305), (55, 42), 20, 0, 360, (160, 175, 190), -1)
    if scenario in ("hand", "baseline", "batch_hand"):
        # Exercise measurable movement, not the removed missing-grid prerequisite.
        # A local occlusion changes pixels without translating the board itself.
        hand = board.copy()
        hand[130:250, 250:370] = np.random.default_rng(1).integers(70, 200, (120, 120, 3), dtype=np.uint8)
    shadow = cv2.imread(str(folder / "rk3562_shadow_during_20261013.jpg"))
    moved = cv2.warpAffine(board, np.float32([[1, 0, 24], [0, 1, 0]]), (board.shape[1], board.shape[0]))
    events, waits, builds = [], [], []
    runtime = {"geometry": prior_lock, "worker_geometry": prior_lock}
    active_gate = None
    checking_stability = False
    injected = False
    remaining_hand = 0
    baseline_samples = 0
    lit_samples = 0
    real_find_visible_grid = calibration_stability.find_visible_grid

    def record(kind, **details):
        events.append({"kind": kind, "status": service.status(), **details})

    class Led(FakeLed):
        current = None
        active = ()

        def clear(self, *, strict=False):
            self.current = None
            self.active = ()
            record("clear")
            return super().clear(strict=strict)

        def set_rgb_points(self, points, *, strict=False):
            nonlocal lit_samples
            assert strict
            self.active = tuple((point["row"], point["col"]) for point in points)
            self.current = self.active[0]
            lit_samples = 0
            record("show", coord=self.current, active=self.active)
            return {"ok": True, "shown_at": time.monotonic(), "errors": []}

    class Capture(_LogicalBoardCapture):
        def grab_fresh(self, **kwargs):
            nonlocal injected, remaining_hand, baseline_samples, lit_samples
            assert self.seq < 150, "calibration failed to make progress"
            frame, seq, ts = super().grab_fresh(**kwargs)
            phase_now = service.status()["phase"]
            if not checking_stability and phase_now == "building_baseline":
                baseline_samples += 1
            if not checking_stability and led.current is not None:
                lit_samples += 1
            if not injected and (
                scenario == "hand"
                and not checking_stability
                and phase_now == "flashing_corners"
                and led.current is None
                or scenario == "batch_hand"
                and led.active == FIVE_POINT_ANCHORS
                and lit_samples == 2
                or scenario == "baseline"
                and baseline_samples == 3
            ):
                injected, remaining_hand = True, 4
            label = "board"
            if remaining_hand:
                frame, label = hand.copy(), "hand"
                remaining_hand -= 1
            elif scenario == "shadow" and led.active == FIVE_POINT_ANCHORS and lit_samples == 2:
                frame, label = shadow.copy(), "shadow"
            elif scenario == "batch_moved_before_confirmation" and lit_samples >= 5 and not led.active:
                frame, label = moved.copy(), "moved"
            elif (
                scenario
                in (
                    "moved",
                    "batch_moved",
                    "reflection_moved",
                    "reflection_slow_moved",
                    "reflection_board_moved",
                )
                and baseline_samples >= 3
            ):
                frame, label = moved.copy(), "moved"
                if scenario == "reflection_slow_moved":
                    frame = cv2.warpAffine(
                        board, np.float32([[1, 0, baseline_samples - 2], [0, 1, 0]]), (board.shape[1], board.shape[0])
                    )
                elif scenario == "reflection_board_moved":
                    mask = np.zeros(board.shape[:2], np.uint8)
                    cv2.fillConvexPoly(mask, physical_quad.astype(np.int32), 1)
                    frame = board.copy()
                    frame[mask.astype(bool)] = moved[mask.astype(bool)]
            if led.current is not None and label != "hand":
                for row, col in led.active:
                    x, y = cv2.perspectiveTransform(np.float32([[[col, row]]]), physical_h)[0, 0]
                    cv2.circle(frame, (round(x), round(y)), 5, (40, 255, 40), -1)
            record(
                "capture",
                seq=seq,
                label=label,
                stability=checking_stability,
                settle_ms=kwargs.get("settle_ms"),
                frame=frame,
            )
            return frame, seq, ts

    led, capture = Led(), Capture(board)
    lock = object()

    def factory(**kwargs):
        calibrator = FivePointLedGeometryCalibrator(**kwargs)

        def build_lock(fit, frames, detected, attempts):
            # Existing successful calibrator tests cover the real _build_lock. Keep
            # the actual fit, frame guards and whole-set retry loop in this chain.
            builds.append(frames)
            assert fit.ok and len(detected) == 5
            return lock

        calibrator._build_lock = build_lock
        return calibrator

    def suspend():
        runtime["worker_geometry"] = None
        record("suspend")

    def invalidate():
        runtime["geometry"] = None
        runtime["worker_geometry"] = None
        record("degraded")

    def resume():
        runtime["worker_geometry"] = runtime["geometry"]
        record("resume", worker_geometry=runtime["worker_geometry"])

    service = GeometryCalibrationService(
        led=led,
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=factory,
        initial_lock=prior_lock,
        on_suspend=suspend,
        on_degraded=invalidate,
        on_resume=resume,
    )
    if prior_lock is not None:
        service._status.update(phase="waiting_empty", session_calibrated=True)
    capture.status = service.status
    service._converge_exposure = lambda **_kwargs: record("exposure")
    service._prepare_drift_monitor = lambda _lock: None
    service._persist_legacy = lambda _lock: record("publish")
    real_wait, real_anchor = service._wait_stable, service._anchor_observed

    def wait(gate, phase, current, *, reset=True):
        nonlocal active_gate, checking_stability
        active_gate, checking_stability = gate, True
        first = capture.seq
        try:
            real_wait(gate, phase, current, reset=reset)
        finally:
            checking_stability = False
            waits.append((phase, current, reset, capture.seq - first, gate))
            record("wait_end")

    def anchor(row, col, point, color):
        real_anchor(row, col, point, color)
        record("anchor", coord=(row, col))

    service._wait_stable, service._anchor_observed = wait, anchor
    original_find = calibration_stability.find_visible_grid
    if scenario in ("reflection_moved", "reflection_slow_moved", "reflection_board_moved"):
        calibration_stability.find_visible_grid = lambda frame, previous=None: (
            None if service.status()["phase"] == "building_baseline" else real_find_visible_grid(frame, previous)
        )
    try:
        service._run()
        if scenario == "reflection":
            assert service.status()["phase"] == "failed", service.status()
            assert service.status()["error"] == "grid_rois_unavailable"
            assert service.status()["grid_warning"] == "grid_not_visible"
            assert [event["active"] for event in events if event["kind"] == "show"] == []
            assert led.current is None
            return events, waits, builds
        if scenario in (
            "moved",
            "batch_moved",
            "batch_moved_before_confirmation",
            "reflection_moved",
            "reflection_slow_moved",
            "reflection_board_moved",
        ):
            assert service.status()["phase"] == "failed", service.status()
            assert service.status()["error"] == "board_moved"
            expected_phase = "verifying" if scenario == "batch_moved_before_confirmation" else "building_baseline"
            assert service.status()["stopped_phase"] == expected_phase
            assert service.current_lock is prior_lock
            assert len(builds) == 0
            assert not any(event["kind"] == "publish" for event in events)
            if prior_lock is not None:
                with pytest.raises(ValueError, match="no longer matches the moved board"):
                    service.confirm_existing()
            shows = [event["active"] for event in events if event["kind"] == "show"]
            assert shows == [FIVE_POINT_ANCHORS]
            assert led.current is None
            return events, waits, builds
        assert service.status()["phase"] == "ready", service.status()
        assert service.current_lock is lock
        assert led.current is None
        assert [event["coord"] for event in events if event["kind"] == "anchor"] == list(FIVE_POINT_ANCHORS)
        assert len(builds) == 1 and len(builds[0]) == 8
        return events, waits, builds
    finally:
        calibration_stability.find_visible_grid = original_find
        service.stop()


@pytest.mark.parametrize("scenario", ["stable", "shadow"])
def test_real_five_point_chain_keeps_stability_and_accepts_person_shadow(tmp_path, scenario):
    events, waits, _builds = _run_five_point_live_chain(tmp_path, scenario)
    assert [count for _phase, _current, _reset, count, _gate in waits] == [5, 5, 1, 1]
    assert [reset for _phase, _current, reset, _count, _gate in waits] == [True, True, False, False]
    assert len({id(gate) for _phase, _current, _reset, _count, gate in waits}) == 1
    assert [event["active"] for event in events if event["kind"] == "show"] == [FIVE_POINT_ANCHORS]
    samples = [event for event in events if event["kind"] == "capture"]
    assert all(event["status"]["pause_reason"] is None for event in samples[10:])
    assert all(
        event["status"]["phase"] not in ("waiting_stable", "obstructed", "lighting_paused") for event in samples[10:]
    )
    if scenario == "shadow":
        shaded = [i for i, event in enumerate(samples) if event["label"] == "shadow"]
        assert len(shaded) == 1
        index = shaded[0]
        assert [event["label"] for event in samples[index - 1 : index + 2]] == ["board", "shadow", "board"]
        assert all(not event["stability"] for event in samples[index - 1 : index + 2])


def test_real_reflection_without_grid_fails_without_single_led_fallback(tmp_path):
    events, _waits, builds = _run_five_point_live_chain(tmp_path, "reflection")
    assert builds == []
    assert not any(event["kind"] == "show" for event in events)
    assert not any(event["kind"] == "anchor" for event in events)
    assert not any(event["kind"] == "publish" for event in events)
    assert any(event["status"].get("grid_warning") == "grid_not_visible" for event in events)


def test_missing_grid_still_rejects_board_moved_before_baseline(tmp_path):
    events, _waits, builds = _run_five_point_live_chain(tmp_path, "reflection_moved")
    assert builds == []
    assert not any(event["kind"] == "publish" for event in events)


@pytest.mark.parametrize("scenario", ["reflection_slow_moved", "reflection_board_moved"])
def test_missing_grid_rejects_baseline_displacement_with_stationary_background(tmp_path, scenario):
    events, _waits, builds = _run_five_point_live_chain(tmp_path, scenario)
    assert builds == []
    assert not any(event["kind"] == "publish" for event in events)


def test_real_five_point_dark_motion_retries_batch_without_single_led_fallback(tmp_path):
    events, waits, _builds = _run_five_point_live_chain(tmp_path, "hand")
    first = next(i for i, event in enumerate(events) if event.get("label") == "hand")
    assert events[first + 1]["kind"] == "clear"
    assert events[first + 1]["status"]["phase"] == "waiting_stable"
    assert events[first + 1]["status"]["pause_reason"] == "board_motion"
    hands = [event for event in events if event.get("label") == "hand"]
    assert len(hands) == 4
    assert all(np.array_equal(event["frame"], hands[0]["frame"]) for event in hands)
    next_show = next(i for i in range(first + 1, len(events)) if events[i]["kind"] == "show")
    recovery = [event for event in events[first + 1 : next_show] if event["kind"] == "capture"]
    required = waits[3][4].required_frames
    assert [event["label"] for event in recovery] == ["hand"] * 3 + ["board"] * (required + 2)
    assert all(event["stability"] for event in recovery[:-1])
    assert all(event["status"]["detected_anchors"] == [] for event in recovery)
    assert recovery[3]["status"]["phase"] == "waiting_stable"  # first frame after the movement
    assert waits[3][4] is not waits[2][4]
    assert waits[3][0:4] == ("flashing_corners", 0, False, 4 + required)
    assert [event["active"] for event in events if event["kind"] == "show"] == [FIVE_POINT_ANCHORS]


def test_real_five_point_chain_discards_interrupted_baseline_without_reflashing(tmp_path):
    events, waits, builds = _run_five_point_live_chain(tmp_path, "baseline")
    assert [event["active"] for event in events if event["kind"] == "show"] == [FIVE_POINT_ANCHORS]
    baseline = [
        event
        for event in events
        if event["kind"] == "capture" and not event["stability"] and event["status"]["phase"] == "building_baseline"
    ]
    assert len(baseline) == 11  # two accepted, one interruption, then a new complete set
    assert [event["label"] for event in baseline] == ["board", "board", "hand"] + ["board"] * 8
    assert all(event["settle_ms"] == 100.0 for event in baseline)
    assert [id(frame) for frame in builds[0]] == [id(event["frame"]) for event in baseline[3:]]
    assert waits[-1][0:4] == ("building_baseline", 5, False, 4 + waits[-1][4].required_frames)
    assert all(len(event["status"]["detected_anchors"]) == 5 for event in events if event.get("label") == "hand")


def test_live_baseline_rejects_stably_moved_board_after_five_anchors(tmp_path):
    events, waits, builds = _run_five_point_live_chain(tmp_path, "moved")
    assert any(event.get("label") == "moved" for event in events)
    assert waits[-1][0] == "building_baseline"
    assert builds == []


def test_moved_baseline_invalidates_prior_ready_lock_before_resuming_worker(tmp_path):
    prior_lock = object()
    events, _waits, _builds = _run_five_point_live_chain(tmp_path, "moved", prior_lock=prior_lock)
    degraded = [event for event in events if event["kind"] == "degraded"]
    resumed = [event for event in events if event["kind"] == "resume"]
    assert len(degraded) == len(resumed) == 1
    assert events.index(degraded[0]) < events.index(resumed[0])
    assert degraded[0]["status"]["session_calibrated"] is False
    assert degraded[0]["status"]["lock_moved"] is True
    assert degraded[0]["status"]["capabilities"]["geometry_ready"] is False
    assert resumed[0]["worker_geometry"] is None


def test_live_five_point_batch_confirms_all_anchors_after_a_clean_post_clear_frame(tmp_path):
    events, _waits, _builds = _run_five_point_live_chain(tmp_path, "batch_stable")
    shows = [event for event in events if event["kind"] == "show"]
    assert [event["active"] for event in shows] == [FIVE_POINT_ANCHORS]
    show = events.index(shows[0])
    captures = events[show + 1 : show + 6]
    assert all(event["kind"] == "capture" and not event["stability"] for event in captures)
    assert all(event["status"]["detected_anchors"] == [] for event in captures)
    first_anchor = next(i for i, event in enumerate(events) if event["kind"] == "anchor")
    assert [event["kind"] for event in events[show + 6 : first_anchor]] == ["clear", "capture"]


def test_live_five_point_batch_obstruction_recovers_with_fresh_batch(tmp_path, monkeypatch):
    from katrain.vision.calibration_stability import CalibrationStabilityGate

    roi_gates = []
    anchor_roi = CalibrationStabilityGate.anchor_roi

    def tracked_roi(gate, row, col):
        roi_gates.append(gate)
        return anchor_roi(gate, row, col)

    monkeypatch.setattr(CalibrationStabilityGate, "anchor_roi", tracked_roi)
    events, waits, _builds = _run_five_point_live_chain(tmp_path, "batch_hand")
    show_indices = [index for index, event in enumerate(events) if event["kind"] == "show"]
    assert [events[index]["active"] for index in show_indices] == [
        FIVE_POINT_ANCHORS,
        FIVE_POINT_ANCHORS,
    ]
    recovery = events[show_indices[0] : show_indices[1]]
    first_hand = next(index for index, event in enumerate(recovery) if event.get("label") == "hand")
    assert recovery[first_hand + 1]["kind"] == "clear"
    assert recovery[first_hand + 1]["status"]["pause_reason"] == "board_motion"
    assert all(event["status"]["detected_anchors"] == [] for event in recovery)
    assert waits[3][4] is not waits[2][4]
    assert waits[3][3] >= waits[3][4].required_frames + 1
    assert roi_gates[-5:] == [waits[3][4]] * 5


@pytest.mark.parametrize("scenario", ["batch_moved_before_confirmation", "batch_moved"])
def test_live_five_point_batch_rejects_displacement_before_baseline_commit(tmp_path, scenario):
    events, _waits, builds = _run_five_point_live_chain(tmp_path, scenario, prior_lock=object())
    assert builds == []
    assert any(event.get("label") == "moved" for event in events)
    assert any(event["kind"] == "degraded" for event in events)
    if scenario == "batch_moved_before_confirmation":
        assert not any(event["kind"] == "anchor" for event in events)
    else:
        assert [event["coord"] for event in events if event["kind"] == "anchor"] == list(FIVE_POINT_ANCHORS)


def test_live_calibration_reuses_stability_between_all_five_points_and_baseline(tmp_path):
    board = cv2.imread(str(Path(__file__).parent / "data" / "rk3562_empty_board_20261013.jpg"))
    capture = _LogicalBoardCapture(board)
    checkpoints = []
    exposure_counts = []

    def exercise(calibrator):
        for index in range(6):
            phase = "flashing_corners" if index < 4 else "verifying" if index == 4 else "building_baseline"
            before = len(capture.samples)
            calibrator.before_capture(phase, index, 5)
            checkpoints.append((len(capture.samples) - before, service.status()))
            if index < 5:
                calibrator.anchor_observer(index, index, (100.0 + index, 100.0), "green")

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=lambda **kwargs: _LiveCallbackCalibrator(exercise=exercise, **kwargs),
    )
    capture.status = service.status
    service._converge_exposure = lambda **_kwargs: exposure_counts.append(len(capture.samples))
    try:
        service._run()
        assert exposure_counts == [0, 5]  # both exposure transitions still need the full five-frame gate
        assert len(capture.samples) - sum(count for count, _ in checkpoints) == 10
        assert [count for count, _ in checkpoints] == [1] * 6
        assert [status["phase"] for _, status in checkpoints] == [
            "flashing_corners",
            "flashing_corners",
            "flashing_corners",
            "flashing_corners",
            "verifying",
            "building_baseline",
        ]
        assert [status["progress"]["current"] for _, status in checkpoints] == list(range(6))
        assert [len(status["detected_anchors"]) for _, status in checkpoints] == list(range(6))
        for status, cutoff, settle_ms, _seq, ts in capture.samples[10:]:
            assert status["phase"] != "waiting_stable"
            assert status["pause_reason"] is None
            assert ts > cutoff + settle_ms / 1000.0
        assert len(service.status()["detected_anchors"]) == 5
    finally:
        service.stop()


def test_stability_release_checks_motion_in_the_first_capture_frame(tmp_path):
    board = cv2.imread(str(Path(__file__).parent / "data" / "rk3562_empty_board_20261013.jpg"))
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=_LogicalBoardCapture(board),
        save_path=tmp_path / "geometry.npz",
    )
    gate = CalibrationStabilityGate()
    try:
        service._wait_stable(gate, "flashing_corners", 2)
        with pytest.raises(CalibrationInterrupted, match="board_motion"):
            service._guard_live_frame(gate, np.roll(board, 20, axis=1), dark=True)
        assert gate.stable_frames == 0
        assert gate.motion.prev_frame is None
        assert gate.capture_motion.prev_frame is None
        assert service.status()["phase"] == "waiting_stable"
        assert service.status()["pause_reason"] == "board_motion"
    finally:
        service.stop()


def test_capture_guard_accepts_shadow_round_trip_without_repriming(tmp_path):
    folder = Path(__file__).parent / "data"
    before = cv2.imread(str(folder / "rk3562_shadow_before_20261013.jpg"))
    shadow = cv2.imread(str(folder / "rk3562_shadow_during_20261013.jpg"))
    capture = _LogicalBoardCapture(before)
    resumed_counts = []
    guarded_statuses = []

    def exercise(calibrator):
        # The initial _run stability gates prime on before. Never observe(shadow).
        for frame in (before, shadow, before):
            calibrator.frame_guard(frame, True)
            guarded_statuses.append(service.status())
        previous = len(capture.samples)
        calibrator.before_capture("flashing_corners", 1, 5)
        resumed_counts.append(len(capture.samples) - previous)

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=lambda **kwargs: _LiveCallbackCalibrator(exercise=exercise, **kwargs),
    )
    capture.status = service.status
    try:
        service._run()
        assert len(guarded_statuses) == 3
        assert all(status["pause_reason"] is None for status in guarded_statuses)
        assert resumed_counts == [1]
    finally:
        service.stop()


@pytest.mark.parametrize("invalid", ["none", "repeat_seq", "float_seq", "stale_ts", "settling_ts", "nan_ts"])
def test_stability_rejects_missing_or_cached_frames(tmp_path, invalid):
    board = cv2.imread(str(Path(__file__).parent / "data" / "rk3562_empty_board_20261013.jpg"))

    class InvalidCapture(_LogicalBoardCapture):
        def grab_fresh(self, **kwargs):
            frame, seq, ts = super().grab_fresh(**kwargs)
            if self.seq > 2:
                raise AssertionError("stability consumed frames after invalid evidence")
            if self.seq == 2:
                cutoff = kwargs.get("after_ts", ts)
                if invalid == "none":
                    frame = None
                elif invalid == "repeat_seq":
                    seq -= 1
                elif invalid == "float_seq":
                    seq = float(seq)
                elif invalid == "stale_ts":
                    ts = cutoff
                elif invalid == "settling_ts":
                    ts = cutoff + kwargs["settle_ms"] / 2000.0
                else:
                    ts = float("nan")
            return frame, seq, ts

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=InvalidCapture(board),
        save_path=tmp_path / "geometry.npz",
    )
    try:
        with pytest.raises(RuntimeError, match="no_frames"):
            service._wait_stable(CalibrationStabilityGate(), "flashing_corners", 0)
    finally:
        service.stop()


@pytest.mark.parametrize("when", ["before_capture", "after_capture"])
def test_stability_cancellation_takes_priority_over_frame_acceptance(tmp_path, when):
    board = cv2.imread(str(Path(__file__).parent / "data" / "rk3562_empty_board_20261013.jpg"))
    capture = _LogicalBoardCapture(board)
    service = GeometryCalibrationService(led=FakeLed(), capture=capture, save_path=tmp_path / "geometry.npz")
    grab = capture.grab_fresh

    def cancelling_grab(**kwargs):
        frame, seq, ts = grab(**kwargs)
        service._cancel_event.set()
        return None, seq, ts  # cancellation wins over missing-frame failure too

    if when == "before_capture":
        service._cancel_event.set()
    else:
        capture.grab_fresh = cancelling_grab
    try:
        with pytest.raises(CalibrationCancelled):
            service._wait_stable(CalibrationStabilityGate(), "flashing_corners", 0)
        assert capture.seq == (0 if when == "before_capture" else 1)
    finally:
        service.stop()


def test_stability_does_not_capture_after_led_clear_failure(tmp_path):
    board = cv2.imread(str(Path(__file__).parent / "data" / "rk3562_empty_board_20261013.jpg"))
    led = FakeLed()
    led.clear = lambda **_kwargs: {"ok": False, "shown_at": 1.0}
    capture = _LogicalBoardCapture(board)
    service = GeometryCalibrationService(led=led, capture=capture, save_path=tmp_path / "geometry.npz")
    try:
        with pytest.raises(RuntimeError, match="led_clear_failed"):
            service._wait_stable(CalibrationStabilityGate(), "flashing_corners", 0)
        assert capture.seq == 0
    finally:
        service.stop()


def test_lighting_recheck_discards_stability_and_requires_fresh_frames(tmp_path):
    board = cv2.imread(str(Path(__file__).parent / "data" / "rk3562_empty_board_20261013.jpg"))
    capture = _LogicalBoardCapture(board)
    service = GeometryCalibrationService(led=FakeLed(), capture=capture, save_path=tmp_path / "geometry.npz")
    gate = CalibrationStabilityGate()
    service._converge_exposure = lambda **_kwargs: None
    try:
        service._wait_stable(gate, "flashing_corners", 2)
        service._lighting_recheck.set()
        service._wait_lighting("frame_overexposed", gate)
        assert gate.stable_frames == 0
        count = capture.seq
        service._wait_stable(gate, "flashing_corners", 2, reset=False)
        assert capture.seq - count == 5
        assert service.status()["progress"]["current"] == 2
    finally:
        service.stop()


@pytest.mark.parametrize("cancelled", [False, True])
def test_lighting_recheck_missing_frame_fails_without_reporting_underexposure(tmp_path, cancelled):
    service = GeometryCalibrationService(led=FakeLed(), capture=FakeCapture(), save_path=tmp_path / "geometry.npz")
    service._converge_exposure = lambda **_kwargs: None
    service._lighting_recheck.set()
    grabs = []

    def missing(**_kwargs):
        # Keep the old implementation bounded without providing a second frame.
        grabs.append(True)
        if len(grabs) > 1:
            raise AssertionError("lighting recheck consumed frames after missing evidence")
        if cancelled:
            service._cancel_event.set()
        else:
            service._lighting_recheck.set()
        return None, 1, time.monotonic()

    service.capture.grab_fresh = missing
    try:
        with pytest.raises(
            CalibrationCancelled if cancelled else RuntimeError, match=None if cancelled else "no_frames"
        ):
            service._wait_lighting("frame_overexposed", CalibrationStabilityGate())
        assert service.status()["pause_reason"] != "frame_underexposed"
    finally:
        service.stop()


def test_static_missing_grid_fails_without_flashing_leds(tmp_path):
    board = cv2.imread(str(Path(__file__).parent / "data" / "rk3562_empty_board_20261013.jpg"))
    cv2.ellipse(board, (170, 305), (55, 42), 20, 0, 360, (160, 175, 190), -1)

    class UnseenLed(FakeLed):
        flashes = 0

        def set_rgb_points(self, *_args, **_kwargs):
            self.flashes += 1
            return {"ok": True, "shown_at": time.monotonic(), "errors": []}

    led = UnseenLed()
    service = GeometryCalibrationService(
        led=led, capture=_LogicalBoardCapture(board), save_path=tmp_path / "geometry.npz"
    )
    service.start(trigger="manual", empty_confirmed=True)
    deadline = time.monotonic() + 2
    while service.status()["phase"] != "failed" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert service.status()["phase"] == "failed"
    assert service.status()["error"] == "grid_rois_unavailable"
    assert led.flashes == 0
    assert service.wait(timeout=2)
    service.stop()


def test_bright_frame_pauses_without_flash_and_requires_recheck(tmp_path):
    class NoFlashLed(FakeLed):
        flashes = 0

        def set_rgb_points(self, *_args, **_kwargs):
            self.flashes += 1

    led = NoFlashLed()
    service = GeometryCalibrationService(
        led=led,
        capture=_LogicalBoardCapture(np.full((360, 640, 3), 255, np.uint8)),
        save_path=tmp_path / "geometry.npz",
    )
    service.start(trigger="manual", empty_confirmed=True)
    deadline = time.monotonic() + 2
    while service.status()["phase"] != "lighting_paused" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert service.status()["pause_reason"] == "frame_overexposed"
    assert led.flashes == 0
    assert service.status()["progress"] == {"current": 0, "total": 5}
    service.recheck_lighting()
    with pytest.raises(ValueError):
        service.recheck_lighting()
    deadline = time.monotonic() + 2
    while service.status()["phase"] != "lighting_paused" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert led.flashes == 0
    service.cancel()
    assert service.wait(timeout=2)
    service.stop()


def test_success_persists_geometry_and_replay_safe_control_strategy_together(tmp_path):
    lock = _synth()
    persisted = []

    def persist_state(geometry, strategy, before_publish):
        before_publish()
        persisted.append((geometry, strategy))

    class ManualCapture(FakeCapture):
        current_auto_exposure = CAMERA_AUTO_EXPOSURE_OFF
        current_exposure = 321.0
        controls_effective = True

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=ManualCapture(),
        save_path=tmp_path / "unused.npz",
        persist_state=persist_state,
        calibrator_factory=lambda **kwargs: ResultCalibrator(CalibrationResult(ok=True, lock=lock), **kwargs),
    )

    service.start(trigger="manual", empty_confirmed=True)
    service.wait(timeout=2)

    assert service.status()["phase"] == "ready"
    assert persisted == [(lock, "hardware_auto_then_lock")]
    assert not (tmp_path / "unused.npz").exists()


@pytest.mark.parametrize("shadow_exposure", [321.0, 5000.0, float("nan"), None])
def test_success_never_persists_unreliable_exposure_readback(tmp_path, shadow_exposure):
    lock = _synth()
    persisted = []

    class InvalidCapture(FakeCapture):
        current_auto_exposure = CAMERA_AUTO_EXPOSURE_OFF
        current_exposure = shadow_exposure
        controls_effective = True

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=InvalidCapture(),
        save_path=tmp_path / "unused.npz",
        persist_state=lambda *args: persisted.append(args),
        calibrator_factory=lambda **kwargs: ResultCalibrator(CalibrationResult(ok=True, lock=lock), **kwargs),
    )

    service.start(trigger="manual", empty_confirmed=True)
    service.wait(timeout=2)

    assert service.status()["phase"] == "ready"
    assert len(persisted) == 1
    assert persisted[0][0] is lock
    assert persisted[0][1] == "hardware_auto_then_lock"
    assert len(persisted[0]) == 3  # lock, strategy, before_publish; no exposure readback


@pytest.mark.parametrize(
    ("auto_exposure", "controls_effective"),
    [(CAMERA_AUTO_EXPOSURE_ON, True), (CAMERA_AUTO_EXPOSURE_OFF, False), (None, True)],
)
def test_success_refuses_to_persist_without_verified_manual_mode(tmp_path, auto_exposure, controls_effective):
    lock = _synth()
    persisted = []

    class InvalidCapture(FakeCapture):
        current_auto_exposure = auto_exposure
        current_exposure = 5000.0

    capture = InvalidCapture()
    capture.controls_effective = controls_effective
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        persist_state=lambda *args: persisted.append(args),
        calibrator_factory=lambda **kwargs: ResultCalibrator(CalibrationResult(ok=True, lock=lock), **kwargs),
    )

    service.start(trigger="manual", empty_confirmed=True)
    service.wait(timeout=2)

    assert service.status()["phase"] == "failed"
    assert persisted == []
    assert service.current_lock is None


def test_failure_preserves_last_valid_lock(tmp_path):
    old = _synth()
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FakeCapture(),
        save_path=tmp_path / "geometry.npz",
        initial_lock=old,
        calibrator_factory=lambda **kwargs: ResultCalibrator(
            CalibrationResult(ok=False, reason="anchor_not_found:0,0"), **kwargs
        ),
    )

    service.start(trigger="manual", empty_confirmed=True)
    service.wait(timeout=2)

    status = service.status()
    assert status["phase"] == "failed"
    assert status["session_calibrated"] is False
    assert status["last_valid"] is True
    assert service.current_lock is old
    assert not (tmp_path / "geometry.npz").exists()


def test_vision_is_suspended_before_calibrate_and_resumed_after_success(tmp_path):
    # The RKNN worker burns ~1 core continuously (warp+CLAHE+detect). Recognising a board
    # that is being re-calibrated is pointless AND starves the calibration/status/UI, so the
    # worker must be suspended for the whole run and resumed after.
    events = []
    lock = _synth()
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FakeCapture(),
        save_path=tmp_path / "geometry.npz",
        on_suspend=lambda: events.append("suspend"),
        on_resume=lambda: events.append("resume"),
        calibrator_factory=lambda **kwargs: RecordingCalibrator(
            CalibrationResult(ok=True, lock=lock), events, **kwargs
        ),
    )

    service.start(trigger="auto", empty_confirmed=True)
    service.wait(timeout=2)

    assert events == ["suspend", "calibrate", "resume"]
    assert service.status()["phase"] == "ready"


def test_vision_is_resumed_even_when_calibration_fails(tmp_path):
    # On failure/cancel the worker must be un-suspended so recognition resumes on the previous
    # lock — otherwise a failed recal leaves the box permanently blind.
    events = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FakeCapture(),
        save_path=tmp_path / "geometry.npz",
        initial_lock=_synth(),
        on_suspend=lambda: events.append("suspend"),
        on_resume=lambda: events.append("resume"),
        calibrator_factory=lambda **kwargs: RecordingCalibrator(
            CalibrationResult(ok=False, reason="anchor_not_found:0,0"), events, **kwargs
        ),
    )

    service.start(trigger="manual", empty_confirmed=True)
    service.wait(timeout=2)

    assert events == ["suspend", "calibrate", "resume"]
    assert service.status()["phase"] == "failed"


def test_rejects_concurrent_start_and_cancel_clears_led(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    led = FakeLed()

    class BlockingCalibrator:
        def __init__(self, cancel_event, **_kwargs):
            self.cancel_event = cancel_event

        def calibrate(self):
            entered.set()
            release.wait(timeout=2)
            return CalibrationResult(ok=False, reason="cancelled" if self.cancel_event.is_set() else "failed")

    service = GeometryCalibrationService(
        led=led,
        capture=FakeCapture(),
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=BlockingCalibrator,
    )
    service.start(trigger="auto", empty_confirmed=True)
    assert entered.wait(timeout=1)

    try:
        service.start(trigger="manual", empty_confirmed=True)
        raise AssertionError("expected CalibrationBusy")
    except CalibrationBusy:
        pass
    service.cancel()
    release.set()
    service.wait(timeout=2)

    assert service.status()["phase"] == "cancelled"
    assert led.clear_calls >= 1


def test_requires_explicit_empty_board_confirmation(tmp_path):
    service = GeometryCalibrationService(led=FakeLed(), capture=FakeCapture(), save_path=tmp_path / "g.npz")

    try:
        service.start(trigger="auto", empty_confirmed=False)
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "empty" in str(exc)


def test_confirm_existing_promotes_loaded_lock_without_recalibration(tmp_path):
    old = _synth()
    promoted = []
    capture = FreshFakeCapture()
    save_path = tmp_path / "geometry.npz"
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=save_path,
        initial_lock=old,
        on_success=promoted.append,
    )

    status = service.confirm_existing()

    assert status["phase"] == "ready"
    assert status["session_calibrated"] is True
    assert status["capabilities"]["geometry_ready"] is True
    assert status["trigger"] == "operator_reuse"
    assert status["geometry_revision"] == 1
    assert promoted == [old]
    assert capture.grab_calls == 1
    assert service._drift_monitor is not None
    assert not save_path.exists()


def test_confirm_existing_rejects_when_reuse_disabled_without_changing_state(tmp_path):
    old = _synth()
    promoted = []
    capture = FreshFakeCapture()
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        initial_lock=old,
        on_success=promoted.append,
        allow_existing_reuse=False,
    )
    service._status.update(phase="failed", error="anchor_not_found:15,15")
    before = service.status()
    monitor = service._drift_monitor

    with pytest.raises(ValueError, match="reuse is disabled"):
        service.confirm_existing()

    assert service.status() == before
    assert service.current_lock is old
    assert service._drift_monitor is monitor
    assert capture.grab_calls == 0
    assert promoted == []
    service.stop()


def test_confirm_existing_recovers_from_failed_calibration_when_lock_is_valid(tmp_path):
    old = _synth()
    promoted = []
    capture = FreshFakeCapture()
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        initial_lock=old,
        on_success=promoted.append,
    )
    service._status["phase"] = "failed"
    service._status["error"] = "anchor_not_found:15,15"
    service._status["stopped_phase"] = "verifying"

    status = service.confirm_existing()

    assert status["phase"] == "ready"
    assert status["session_calibrated"] is True
    assert status["trigger"] == "operator_reuse"
    assert status["error"] is None
    assert status["stopped_phase"] is None
    assert promoted == [old]
    assert capture.grab_calls == 1


def test_confirm_existing_rejects_missing_lock(tmp_path):
    service = GeometryCalibrationService(led=FakeLed(), capture=FreshFakeCapture(), save_path=tmp_path / "geometry.npz")

    with pytest.raises(ValueError, match="no existing geometry"):
        service.confirm_existing()


def test_confirm_existing_rejects_disconnected_camera(tmp_path):
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FreshFakeCapture(connected=False),
        save_path=tmp_path / "geometry.npz",
        initial_lock=_synth(),
    )

    with pytest.raises(ValueError, match="camera is not ready"):
        service.confirm_existing()


def test_confirm_existing_cannot_override_degraded_state(tmp_path):
    service = GeometryCalibrationService(
        led=FakeLed(), capture=FreshFakeCapture(), save_path=tmp_path / "geometry.npz", initial_lock=_synth()
    )
    service._status["phase"] = "degraded"

    with pytest.raises(ValueError, match="only be confirmed after restart"):
        service.confirm_existing()
    assert service.status()["phase"] == "degraded"


def test_drift_degraded_invalidates_downstream_geometry(tmp_path):
    # Board bump mid-session must (a) flip to degraded AND (b) invalidate the vision worker,
    # else recognition keeps warping on the stale matrix and judges on a wrong grid.
    invalidated = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FakeCapture(),
        save_path=tmp_path / "geometry.npz",
        initial_lock=_synth(),
        on_degraded=lambda: invalidated.append(True),
    )
    service._status["phase"] = "ready"

    service._apply_drift(FakeDrift(degraded=True))

    assert service.status()["phase"] == "degraded"
    assert service.status()["error"] == "board_moved"
    assert invalidated == [True]
    service.stop()


def test_drift_below_threshold_is_noop(tmp_path):
    invalidated = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FakeCapture(),
        save_path=tmp_path / "geometry.npz",
        initial_lock=_synth(),
        on_degraded=lambda: invalidated.append(True),
    )
    service._status["phase"] = "ready"

    service._apply_drift(FakeDrift(degraded=False))

    assert service.status()["phase"] == "ready"
    assert invalidated == []
    service.stop()


def test_confirm_existing_promotes_without_led(tmp_path):
    # No-LED config: a persisted lock must still be promotable (recognition_ready otherwise
    # sticks false forever, and confirm-existing 404s, stranding physical tsumego).
    old = _synth()
    promoted = []
    service = GeometryCalibrationService(
        led=None,
        capture=FreshFakeCapture(),
        save_path=tmp_path / "geometry.npz",
        initial_lock=old,
        on_success=promoted.append,
    )

    status = service.confirm_existing()

    assert status["phase"] == "ready"
    assert status["session_calibrated"] is True
    assert status["capabilities"]["geometry_ready"] is True
    assert promoted == [old]
    service.stop()  # must not crash with led=None


def test_calibration_requires_led(tmp_path):
    service = GeometryCalibrationService(led=None, capture=FreshFakeCapture(), save_path=tmp_path / "geometry.npz")

    with pytest.raises(ValueError, match="LED is required"):
        service.start(trigger="manual", empty_confirmed=True)
    service.stop()  # cancel() must tolerate led=None


def test_status_publishes_anchor_snapshot_and_resets_it_on_new_start(tmp_path):
    lock = _synth()
    entered_second = threading.Event()
    release_second = threading.Event()
    calls = 0

    class ObservingCalibrator:
        def __init__(self, anchor_observer, **_kwargs):
            nonlocal calls
            calls += 1
            self.call = calls
            self.anchor_observer = anchor_observer

        def calibrate(self):
            if self.call == 1:
                self.anchor_observer(0, 0, (12.5, 34.5), "green")
                return CalibrationResult(ok=True, lock=lock)
            entered_second.set()
            release_second.wait(timeout=2)
            return CalibrationResult(ok=False, reason="stopped")

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FakeCapture(),
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=ObservingCalibrator,
    )

    service.start(trigger="manual", empty_confirmed=True)
    service.wait(timeout=2)
    first = service.status()
    assert first["detected_anchors"] == [{"row": 0, "col": 0, "x": 12.5, "y": 34.5, "color": "green"}]
    assert first["geometry_revision"] == 1

    service.start(trigger="manual", empty_confirmed=True)
    assert entered_second.wait(timeout=1)
    second = service.status()
    assert second["detected_anchors"] == []
    assert second["geometry_revision"] == 1

    release_second.set()
    service.wait(timeout=2)


def test_failed_calibration_keeps_attempts_in_metrics():
    """失败时 attempts 必须留在 status 里 —— 它是唯一能分辨 low_signal /
    ambiguous_blobs / show_failed 的东西(见 spec §2.3)。"""
    led, capture = FakeLed(), FreshFakeCapture()
    attempts = (
        {
            "row": 0,
            "col": 0,
            "color": "green",
            "ok": False,
            "peak": 8.1,
            "area": 0,
            "margin": None,
            "reason": "low_signal",
        },
    )

    class FailingCalibrator:
        def __init__(self, **_kwargs):
            pass

        def calibrate(self):
            return CalibrationResult(ok=False, reason="anchor_not_found:0,0", attempts=attempts)

    service = GeometryCalibrationService(
        led=led,
        capture=capture,
        calibrator_factory=FailingCalibrator,
        save_path="/tmp/unused.npz",
    )
    service.start(trigger="manual", empty_confirmed=True)
    service.wait(5)

    status = service.status()
    assert status["phase"] == "failed"
    assert status["error"] == "anchor_not_found:0,0"
    assert status["metrics"]["attempts"] == [dict(attempts[0])]


def test_exposure_gate_stats_land_in_metrics_exposure_not_attempts():
    """闸拒绝时 metrics 里要有 exposure(供界面说清「摄像头没适应光线」),
    而 attempts 必须是空的 —— 消费方拿 attempts 的长度当真值判断。"""
    stats = {"median": 253.0, "clip_frac": 0.61, "shadow_frac": 0.0}

    class GatedCalibrator:
        def __init__(self, **_kwargs):
            pass

        def calibrate(self):
            return CalibrationResult(ok=False, reason="frame_overexposed", attempts=(), exposure_stats=stats)

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FreshFakeCapture(),
        save_path="/tmp/unused.npz",
        calibrator_factory=GatedCalibrator,
    )
    service.start(trigger="manual", empty_confirmed=True)
    service.wait(5)

    status = service.status()
    assert status["phase"] == "failed"
    assert status["error"] == "frame_overexposed"
    assert status["metrics"]["exposure"] == stats
    assert status["metrics"]["attempts"] == []
    service.stop()


class FakeAutoExposureCapture(FakeCapture):
    """CameraHub 形状的假相机:曝光冻在开机那一刻的过曝值(spec §2.2 白天整帧 254),
    只有硬件 AE 被打开之后才回到带内。

    `converges=False` 模拟怎么调都回不来的相机(逆光/白纸打爆)。
    关回手动**不改变**已经收敛出来的曝光 —— 这是 V4L2 的常规行为,也是本方案的
    前提假设,待板上核实(假设不成立时不会假绿:曝光闸会重新量整帧并如实拒绝)。
    """

    def __init__(self, *, converges=True, initial_level=254, manual_lock_succeeds=True, events=None):
        self.events = events if events is not None else []
        self.converges = converges
        self.initial_level = initial_level
        self.manual_lock_succeeds = manual_lock_succeeds
        self.control_calls = []
        self.grab_calls = 0
        self._auto_on = False
        self.current_auto_exposure = CAMERA_AUTO_EXPOSURE_OFF
        self.controls_effective = None
        self.current_auto_exposure = CAMERA_AUTO_EXPOSURE_OFF

    def is_connected(self):
        return True

    def grab_fresh(self, after_ts=None, settle_ms=150.0):
        self.grab_calls += 1
        level = 150 if (self._auto_on and self.converges) else self.initial_level
        self.events.append(("grab", level))
        return np.full((64, 64, 3), level, np.uint8), self.grab_calls, time.monotonic()

    def request_controls(self, exposure=None, auto_exposure=None):
        self.control_calls.append((exposure, auto_exposure))
        self.events.append(("controls", auto_exposure))
        if auto_exposure is not None and auto_exposure >= CAMERA_AUTO_EXPOSURE_ON:
            self._auto_on = True
            self.current_auto_exposure = CAMERA_AUTO_EXPOSURE_ON
            self.controls_effective = True
            self.current_auto_exposure = auto_exposure
        elif auto_exposure == CAMERA_AUTO_EXPOSURE_OFF:
            self.current_auto_exposure = CAMERA_AUTO_EXPOSURE_OFF
            self.controls_effective = self.manual_lock_succeeds
            if self.manual_lock_succeeds:
                self.current_auto_exposure = auto_exposure


class RestoringFakeCapture(FakeCapture):
    """CaptureService-shaped fake with asynchronous control readback."""

    def __init__(
        self,
        *,
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF,
        current_exposure=320.0,
        initial_level=150,
        restore_succeeds=True,
    ):
        self.current_auto_exposure = current_auto_exposure
        self.current_exposure = current_exposure
        self.initial_exposure = current_exposure
        self.initial_level = initial_level
        self.restore_succeeds = restore_succeeds
        self.controls_effective = True
        self.control_calls = []
        self.grab_calls = 0
        self._pending_controls = None

    def is_connected(self):
        return True

    def request_controls(self, exposure=None, auto_exposure=None):
        self.control_calls.append((exposure, auto_exposure))
        self._pending_controls = (exposure, auto_exposure)
        self.controls_effective = None

    def grab_fresh(self, after_ts=None, settle_ms=150.0):
        self.grab_calls += 1
        if self._pending_controls is not None:
            exposure, auto_exposure = self._pending_controls
            self._pending_controls = None
            is_restore = exposure is None and auto_exposure == CAMERA_AUTO_EXPOSURE_OFF
            if is_restore and not self.restore_succeeds:
                self.controls_effective = False
            else:
                if auto_exposure is not None:
                    self.current_auto_exposure = auto_exposure
                if exposure is not None:
                    self.current_exposure = exposure
                elif auto_exposure == CAMERA_AUTO_EXPOSURE_ON:
                    self.current_exposure = 140.0
                self.controls_effective = True
        level = (
            150
            if self.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON or self.current_exposure == 140.0
            else self.initial_level
        )
        return np.full((64, 64, 3), level, np.uint8), self.grab_calls, time.monotonic()


def _stopped_calibrator_factory(events):
    return lambda **kwargs: RecordingCalibrator(CalibrationResult(ok=False, reason="stopped"), events, **kwargs)


def _result_calibrator_factory(result):
    return lambda **kwargs: ResultCalibrator(result, **kwargs)


def test_failed_calibration_restores_manual_mode_without_replaying_exposure(tmp_path):
    capture = RestoringFakeCapture(current_auto_exposure=1.005, current_exposure=320.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=False, reason="anchor_not_found:0,0")),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["error"] == "anchor_not_found:0,0"
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF)
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_OFF
    assert capture.current_exposure == 320.0
    service.stop()


def test_cancelled_calibration_restores_manual_mode_without_replaying_exposure(tmp_path):
    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=321.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=False, reason="cancelled")),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "cancelled"
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF)
    service.stop()


def test_calibrator_exception_restores_manual_mode_without_replaying_exposure(tmp_path):
    class ExplodingCalibrator:
        def __init__(self, **_kwargs):
            pass

        def calibrate(self):
            raise RuntimeError("calibrator exploded")

    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=322.0)
    service = GeometryCalibrationService(
        led=FakeLed(), capture=capture, save_path=tmp_path / "geometry.npz", calibrator_factory=ExplodingCalibrator
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["error"] == "calibrator exploded"
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF)
    service.stop()


def test_success_keeps_new_manual_exposure(tmp_path):
    capture = RestoringFakeCapture(
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=320.0, initial_level=254
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert capture.control_calls == [
        (None, CAMERA_AUTO_EXPOSURE_ON),
        (None, CAMERA_AUTO_EXPOSURE_OFF),
    ]
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_OFF
    assert capture.current_exposure == 140.0
    service.stop()


def test_success_restores_hardware_auto_exposure_for_live_recognition(tmp_path):
    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_ON, current_exposure=140.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
        restore_auto_exposure_on_success=True,
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert capture.control_calls[-2:] == [
        (None, CAMERA_AUTO_EXPOSURE_OFF),
        (None, CAMERA_AUTO_EXPOSURE_ON),
    ]
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
    service.stop()


def test_failed_calibration_restores_original_hardware_auto_mode_only(tmp_path):
    capture = RestoringFakeCapture(current_auto_exposure=3.005, current_exposure=323.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=False, reason="stopped")),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_ON)
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
    service.stop()


@pytest.mark.parametrize(
    ("auto_exposure", "exposure"),
    [(2.0, 320.0), (float("nan"), 320.0), (CAMERA_AUTO_EXPOSURE_OFF, float("nan"))],
)
def test_invalid_or_unknown_exposure_snapshot_is_not_restored(tmp_path, auto_exposure, exposure):
    capture = RestoringFakeCapture(current_auto_exposure=auto_exposure, current_exposure=exposure)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=False, reason="stopped")),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    expected_calls = [(None, CAMERA_AUTO_EXPOSURE_OFF)]
    if auto_exposure == CAMERA_AUTO_EXPOSURE_OFF:
        expected_calls.append((None, CAMERA_AUTO_EXPOSURE_OFF))
    assert capture.control_calls == expected_calls
    service.stop()


def test_restore_readback_failure_preserves_calibration_failure(tmp_path, caplog):
    class FailRollbackCapture(RestoringFakeCapture):
        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            if len(self.control_calls) >= 2:
                self.restore_succeeds = False
            return super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)

    capture = FailRollbackCapture(
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF,
        current_exposure=324.0,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=False, reason="original failure")),
    )

    with caplog.at_level(logging.WARNING, logger="katrain.web.core.geometry_calibration_service"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "failed"
    assert service.status()["error"] == "original failure"
    assert any("restore" in record.getMessage() for record in caplog.records)
    service.stop()


@pytest.mark.parametrize(
    ("competing_auto_exposure", "competing_exposure", "expect_warning"),
    [(CAMERA_AUTO_EXPOSURE_ON, 327.0, True), (CAMERA_AUTO_EXPOSURE_OFF, 999.0, False)],
)
def test_restore_rejects_success_readback_for_competing_control_request(
    tmp_path, caplog, competing_auto_exposure, competing_exposure, expect_warning
):
    class CompetingControlCapture(RestoringFakeCapture):
        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            result = super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)
            if len(self.control_calls) >= 2 and self.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF):
                self.current_auto_exposure = competing_auto_exposure
                self.current_exposure = competing_exposure
                self.controls_effective = True
            return result

    capture = CompetingControlCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=327.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=False, reason="original failure")),
    )

    with caplog.at_level(logging.WARNING, logger="katrain.web.core.geometry_calibration_service"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    # The anchor failure remains the primary error; a competing restore request is
    # reported separately by the readback warning.
    assert service.status()["error"] == "original failure"
    assert any("restore readback failed" in record.getMessage() for record in caplog.records) is expect_warning
    service.stop()


def test_cancel_before_store_pointer_swap_keeps_old_generation_and_restores_exposure(tmp_path):
    from katrain.web.core.hardware_vision_state import CameraProfile, HardwareVisionStateStore

    store = HardwareVisionStateStore(tmp_path / "hardware-vision")
    old_lock = _synth()
    old_lock.source_width = 640
    old_lock.source_height = 480
    new_lock = _synth()
    new_lock.source_width = 640
    new_lock.source_height = 480
    store.commit(
        old_lock,
        CameraProfile(camera_device="/dev/video73", width=640, height=480),
        generation="old",
    )
    entered = threading.Event()
    release = threading.Event()
    promoted = []

    def persist_state(lock, strategy, before_publish):
        assert strategy == "hardware_auto_then_lock"
        profile = CameraProfile(
            camera_device="/dev/video73",
            width=640,
            height=480,
            strategy=strategy,
        )

        def blocking_before_publish():
            entered.set()
            release.wait(timeout=2)
            before_publish()

        store.commit(lock, profile, generation="new", before_publish=blocking_before_publish)

    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=328.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        persist_state=persist_state,
        initial_lock=old_lock,
        on_success=promoted.append,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=new_lock)),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert entered.wait(timeout=1) is True
    service.cancel()
    release.set()
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "cancelled"
    assert service.current_lock is old_lock
    assert promoted == []
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF)
    current = store.load_current("/dev/video73", 640, 480)
    assert current is not None
    assert current.generation == "old"
    assert current.profile.exposure is None
    np.testing.assert_array_equal(current.geometry.baseline, old_lock.baseline)
    assert (tmp_path / "hardware-vision" / "generations" / "new").is_dir()

    # V2:取消之后「沿用上次标定」能用,而且沿用的是旧锁(不是被取消那次的新锁)
    status = service.confirm_existing()
    assert status["phase"] == "ready"
    assert status["session_calibrated"] is True
    assert service.current_lock is old_lock
    assert promoted == [old_lock]

    service.stop()


def test_cancel_after_store_publish_boundary_does_not_abort_commit(tmp_path):
    from katrain.web.core.hardware_vision_state import CameraProfile, HardwareVisionStateStore

    store = HardwareVisionStateStore(tmp_path / "hardware-vision")
    old_lock = _synth()
    old_lock.source_width = 640
    old_lock.source_height = 480
    new_lock = _synth()
    new_lock.source_width = 640
    new_lock.source_height = 480
    store.commit(
        old_lock,
        CameraProfile(camera_device="/dev/video73", width=640, height=480),
        generation="old",
    )
    boundary_started = threading.Event()
    release = threading.Event()

    def persist_state(lock, strategy, before_publish):
        assert strategy == "hardware_auto_then_lock"
        profile = CameraProfile(
            camera_device="/dev/video73",
            width=640,
            height=480,
            strategy=strategy,
        )

        def blocking_before_publish():
            before_publish()
            boundary_started.set()
            release.wait(timeout=2)

        store.commit(lock, profile, generation="new", before_publish=blocking_before_publish)

    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=331.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        persist_state=persist_state,
        initial_lock=old_lock,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=new_lock)),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert boundary_started.wait(timeout=1) is True
    service.cancel()
    assert service._cancel_event.is_set() is False
    release.set()
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert service.current_lock is new_lock
    assert capture.current_exposure == 331.0
    current = store.load_current("/dev/video73", 640, 480)
    assert current is not None
    assert current.generation == "new"
    assert current.profile.exposure is None
    np.testing.assert_array_equal(current.geometry.baseline, new_lock.baseline)
    service.stop()


def test_cancel_during_legacy_staging_preserves_old_file_and_restores_exposure(tmp_path, monkeypatch):
    import katrain.web.core.geometry_calibration_service as calibration_module
    from katrain.vision.geometry_lock import load_geometry_lock, save_geometry_lock

    old_lock = _synth()
    new_lock = _synth()
    entered = threading.Event()
    release = threading.Event()
    promoted = []
    save_path = tmp_path / "geometry.npz"
    save_geometry_lock(old_lock, save_path)
    real_save = calibration_module.save_geometry_lock

    def blocking_save(lock, path):
        real_save(lock, path)
        entered.set()
        release.wait(timeout=2)

    monkeypatch.setattr(calibration_module, "save_geometry_lock", blocking_save)
    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=329.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=save_path,
        initial_lock=old_lock,
        on_success=promoted.append,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=new_lock)),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert entered.wait(timeout=1) is True
    service.cancel()
    release.set()
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "cancelled"
    assert service.current_lock is old_lock
    assert promoted == []
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF)
    persisted = load_geometry_lock(save_path)
    np.testing.assert_array_equal(persisted.baseline, old_lock.baseline)
    assert persisted.confidence == old_lock.confidence
    service.stop()


def test_legacy_staging_cleanup_failure_does_not_reverse_success(tmp_path, monkeypatch, caplog):
    import katrain.web.core.geometry_calibration_service as calibration_module
    from katrain.vision.geometry_lock import load_geometry_lock, save_geometry_lock

    old_lock = _synth()
    new_lock = _synth()
    save_path = tmp_path / "geometry.npz"
    save_geometry_lock(old_lock, save_path)
    cleanup_attempts = []

    def fail_cleanup(path, *args, **kwargs):
        cleanup_attempts.append(Path(path))
        raise OSError("injected staging cleanup failure")

    monkeypatch.setattr(calibration_module.shutil, "rmtree", fail_cleanup)
    capture = RestoringFakeCapture(
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF,
        current_exposure=334.0,
        initial_level=254,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=save_path,
        initial_lock=old_lock,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=new_lock)),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    with caplog.at_level(logging.WARNING, logger="katrain.web.core.geometry_calibration_service"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    assert cleanup_attempts
    assert service.status()["phase"] == "ready"
    assert service.current_lock is new_lock
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_OFF
    assert capture.current_exposure == 140.0
    persisted = load_geometry_lock(save_path)
    np.testing.assert_array_equal(persisted.baseline, new_lock.baseline)
    assert persisted.confidence == new_lock.confidence
    assert any("staging cleanup failed" in record.getMessage() for record in caplog.records)
    service.stop()


@pytest.mark.parametrize("has_existing_files", [True, False])
def test_legacy_sidecar_replace_failure_restores_files_and_runtime_state(tmp_path, monkeypatch, has_existing_files):
    import katrain.web.core.geometry_calibration_service as calibration_module
    from katrain.vision.geometry_lock import load_geometry_lock, save_geometry_lock

    old_lock = _synth()
    new_lock = _synth()
    save_path = tmp_path / "geometry.npz"
    sidecar_path = save_path.with_suffix(".json")
    if has_existing_files:
        save_geometry_lock(old_lock, save_path)
        old_npz = save_path.read_bytes()
        old_sidecar = sidecar_path.read_bytes()
    real_replace = calibration_module.os.replace
    sidecar_failed = False

    def fail_first_final_sidecar_replace(source, destination):
        nonlocal sidecar_failed
        if Path(destination) == sidecar_path and not sidecar_failed:
            sidecar_failed = True
            raise OSError("injected sidecar replace failure")
        return real_replace(source, destination)

    monkeypatch.setattr(calibration_module.os, "replace", fail_first_final_sidecar_replace)
    capture = RestoringFakeCapture(
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF,
        current_exposure=332.0,
        initial_level=254,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=save_path,
        initial_lock=old_lock,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=new_lock)),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert sidecar_failed is True
    assert service.status()["phase"] == "failed"
    assert service.status()["error"] == "injected sidecar replace failure"
    assert service.current_lock is old_lock
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_OFF
    assert capture.current_exposure == 140.0
    if has_existing_files:
        assert save_path.read_bytes() == old_npz
        assert sidecar_path.read_bytes() == old_sidecar
        persisted = load_geometry_lock(save_path)
        np.testing.assert_array_equal(persisted.baseline, old_lock.baseline)
        assert persisted.confidence == old_lock.confidence
    else:
        assert not save_path.exists()
        assert not sidecar_path.exists()
    service.stop()


def test_legacy_publish_rollback_failure_invalidates_runtime_lock(tmp_path, monkeypatch, caplog):
    import katrain.web.core.geometry_calibration_service as calibration_module
    from katrain.vision.geometry_lock import save_geometry_lock

    old_lock = _synth()
    save_path = tmp_path / "geometry.npz"
    sidecar_path = save_path.with_suffix(".json")
    save_geometry_lock(old_lock, save_path)
    real_replace = calibration_module.os.replace
    npz_replace_count = 0
    sidecar_failed = False

    def fail_publish_and_npz_rollback(source, destination):
        nonlocal npz_replace_count, sidecar_failed
        destination = Path(destination)
        if destination == save_path:
            npz_replace_count += 1
            if npz_replace_count == 2:
                raise OSError("injected npz rollback failure")
        if destination == sidecar_path and not sidecar_failed:
            sidecar_failed = True
            raise OSError("injected sidecar publish failure")
        return real_replace(source, destination)

    monkeypatch.setattr(calibration_module.os, "replace", fail_publish_and_npz_rollback)
    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=333.0)
    invalidated = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=save_path,
        initial_lock=old_lock,
        on_degraded=lambda: invalidated.append(True),
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
    )

    with caplog.at_level(logging.ERROR, logger="katrain.web.core.geometry_calibration_service"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    status = service.status()
    assert status["phase"] == "failed"
    assert "injected sidecar publish failure" in status["error"]
    assert "injected npz rollback failure" in status["error"]
    assert status["last_valid"] is False
    assert status["locked"] is False
    assert service.current_lock is None
    assert capture.current_exposure == 333.0
    assert invalidated == [True]
    assert any("rollback failed" in record.getMessage() for record in caplog.records)
    service.stop()


def test_drift_setup_failure_happens_before_persist_and_promotion(tmp_path):
    class DriftSetupFailureCapture(RestoringFakeCapture):
        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            if self.grab_calls == 2 and self._pending_controls is None:
                self.grab_calls += 1
                raise RuntimeError("drift setup failed")
            return super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)

    old_lock = _synth()
    persisted = []
    promoted = []
    capture = DriftSetupFailureCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=330.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        persist_state=lambda *args: persisted.append(args),
        initial_lock=old_lock,
        on_success=promoted.append,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "failed"
    assert service.status()["error"] == "drift setup failed"
    assert persisted == []
    assert service.current_lock is old_lock
    assert promoted == []
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF)
    service.stop()


def test_save_failure_restores_manual_mode_without_replaying_exposure(tmp_path, monkeypatch):
    def fail_save(_lock, _path):
        raise OSError("disk full")

    monkeypatch.setattr("katrain.web.core.geometry_calibration_service.save_geometry_lock", fail_save)
    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=325.0)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["error"] == "disk full"
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF)
    service.stop()


def test_on_success_failure_after_durable_commit_stays_ready_and_keeps_new_exposure(tmp_path, caplog):
    from katrain.web.core.hardware_vision_state import CameraProfile, HardwareVisionStateStore

    store = HardwareVisionStateStore(tmp_path / "hardware-vision")
    old_lock = _synth()
    old_lock.source_width = 640
    old_lock.source_height = 480
    new_lock = _synth()
    new_lock.source_width = 640
    new_lock.source_height = 480
    store.commit(
        old_lock,
        CameraProfile(camera_device="/dev/video73", width=640, height=480),
        generation="old",
    )
    observed = []

    def persist_state(lock, strategy, before_publish):
        assert strategy == "hardware_auto_then_lock"
        store.commit(
            lock,
            CameraProfile(
                camera_device="/dev/video73",
                width=640,
                height=480,
                strategy=strategy,
            ),
            generation="new",
            before_publish=before_publish,
        )

    def fail_promotion(lock):
        observed.append((service.current_lock, service.status()["phase"], capture.current_exposure, lock))
        raise RuntimeError("promotion failed")

    capture = RestoringFakeCapture(
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF,
        current_exposure=326.0,
        initial_level=254,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        persist_state=persist_state,
        initial_lock=old_lock,
        on_success=fail_promotion,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=new_lock)),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    with caplog.at_level(logging.WARNING, logger="katrain.web.core.geometry_calibration_service"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert service.status()["error"] is None
    assert service.current_lock is new_lock
    assert service._drift_monitor is not None
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_OFF
    assert capture.current_exposure == 140.0
    assert observed == [(new_lock, "ready", 140.0, new_lock)]
    assert any("on_success failed" in record.getMessage() for record in caplog.records)
    current = store.load_current("/dev/video73", 640, 480)
    assert current is not None
    assert current.generation == "new"
    assert current.profile.exposure is None
    np.testing.assert_array_equal(current.geometry.baseline, new_lock.baseline)
    service.stop()


def test_post_pointer_fsync_failure_keeps_store_service_and_exposure_committed(tmp_path, monkeypatch, caplog):
    import katrain.web.core.hardware_vision_state as state_module

    store = state_module.HardwareVisionStateStore(tmp_path / "hardware-vision")
    old_lock = _synth()
    old_lock.source_width = 640
    old_lock.source_height = 480
    new_lock = _synth()
    new_lock.source_width = 640
    new_lock.source_height = 480
    store.commit(
        old_lock,
        state_module.CameraProfile(camera_device="/dev/video73", width=640, height=480),
        generation="old",
    )
    real_fsync_directory = state_module._fsync_directory

    def fail_root_fsync_after_pointer_swap(path):
        if Path(path) == store.root and store.current_path.exists():
            raise OSError("injected root directory fsync failure")
        real_fsync_directory(path)

    monkeypatch.setattr(state_module, "_fsync_directory", fail_root_fsync_after_pointer_swap)

    def persist_state(lock, strategy, before_publish):
        assert strategy == "hardware_auto_then_lock"
        store.commit(
            lock,
            state_module.CameraProfile(
                camera_device="/dev/video73",
                width=640,
                height=480,
                strategy=strategy,
            ),
            generation="new",
            before_publish=before_publish,
        )

    capture = RestoringFakeCapture(
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF,
        current_exposure=326.0,
        initial_level=254,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        persist_state=persist_state,
        initial_lock=old_lock,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=new_lock)),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    with caplog.at_level(logging.WARNING, logger="katrain.web.core.hardware_vision_state"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert service.current_lock is new_lock
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_OFF
    assert capture.current_exposure == 140.0
    current = store.load_current("/dev/video73", 640, 480)
    assert current is not None
    assert current.generation == "new"
    assert current.profile.exposure is None
    np.testing.assert_array_equal(current.geometry.baseline, new_lock.baseline)
    assert any("pointer published" in record.getMessage() for record in caplog.records)
    service.stop()


def test_in_band_exposure_is_still_locked_to_manual_before_calibration():
    events = []
    capture = FakeAutoExposureCapture(initial_level=150, events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert capture.control_calls[0] == (None, CAMERA_AUTO_EXPOSURE_OFF)
    assert events.index(("controls", CAMERA_AUTO_EXPOSURE_OFF)) < events.index("calibrate")
    service.stop()


def test_calibration_stops_when_manual_exposure_readback_fails():
    events = []
    capture = FakeAutoExposureCapture(initial_level=150, manual_lock_succeeds=False, events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    status = service.status()
    assert status["phase"] == "failed"
    assert status["error"] == "manual exposure lock readback failed"
    assert "calibrate" not in events
    service.stop()


def test_manual_exposure_readback_waits_for_the_reader_thread():
    events = []

    class DelayedReadbackCapture(FakeAutoExposureCapture):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._readback_frames_remaining = 0

        def request_controls(self, exposure=None, auto_exposure=None):
            super().request_controls(exposure=exposure, auto_exposure=auto_exposure)
            if auto_exposure == CAMERA_AUTO_EXPOSURE_OFF:
                self.controls_effective = None
                self._readback_frames_remaining = 2

        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            result = super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)
            if self._readback_frames_remaining:
                self._readback_frames_remaining -= 1
                if self._readback_frames_remaining == 0:
                    self.controls_effective = True
            return result

    capture = DelayedReadbackCapture(initial_level=150, events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert "calibrate" in events
    assert events.index("calibrate") == 4  # initial meter, request, then two frames for readback
    service.stop()


def test_manual_exposure_waits_past_three_stale_frames_for_hardware_lock():
    events = []

    class SlowHardwareLockCapture(FakeAutoExposureCapture):
        remaining = 0

        def request_controls(self, exposure=None, auto_exposure=None):
            super().request_controls(exposure=exposure, auto_exposure=auto_exposure)
            if auto_exposure == CAMERA_AUTO_EXPOSURE_OFF:
                self.controls_effective = None
                self.remaining = 5

        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            frame, seq, ts = super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)
            if self.remaining:
                self.remaining -= 1
                if self.remaining:
                    # CameraManager returns the cached frame while the reader
                    # is still inside its hardware-AE-and-lock procedure.
                    return frame, 1, 1.0
                self.controls_effective = True
            return frame, seq, ts

    capture = SlowHardwareLockCapture(initial_level=150, events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True
    assert "calibrate" in events
    assert service.status()["error"] == "stopped"
    service.stop()


@pytest.mark.parametrize("mode", [CAMERA_AUTO_EXPOSURE_ON, float("nan"), None])
def test_successful_control_readback_in_auto_mode_does_not_start_calibration(mode):
    events = []

    class WrongModeCapture(FakeAutoExposureCapture):
        def request_controls(self, exposure=None, auto_exposure=None):
            super().request_controls(exposure=exposure, auto_exposure=auto_exposure)
            self.current_auto_exposure = mode

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=WrongModeCapture(initial_level=150, events=events),
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5)
    assert "calibrate" not in events
    assert service.status()["error"] == "manual exposure lock readback failed"
    service.stop()


def test_cancel_pending_exposure_keeps_geometry_and_restores_controls(tmp_path):
    events = []

    class CancellingCapture(RestoringFakeCapture):
        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            if self._pending_controls == (None, CAMERA_AUTO_EXPOSURE_OFF):
                service.cancel()
                return np.full((64, 64, 3), 150, np.uint8), 1, 1.0
            return super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)

    capture = CancellingCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
    persisted = []
    old_lock = _synth()
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        initial_lock=old_lock,
        persist_state=lambda *args: persisted.append(args),
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5)
    assert service.status()["phase"] == "cancelled"
    assert service.status()["stopped_phase"] == "converging_exposure"
    assert "calibrate" not in events
    assert not persisted
    assert service.current_lock is old_lock
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
    assert capture.controls_effective is True
    service.stop()


def test_cancel_after_suspend_never_enters_calibrator(tmp_path):
    events = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FakeAutoExposureCapture(initial_level=150, events=events),
        save_path=tmp_path / "unused.npz",
        on_suspend=lambda: service.cancel(),
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=1)
    assert service.status()["phase"] == "cancelled"
    assert service.status()["stopped_phase"] == "converging_exposure"
    assert "calibrate" not in events
    service.stop()


def test_pending_controls_time_out_without_led_or_light_diagnosis(tmp_path):
    events = []

    class PendingCapture(FakeAutoExposureCapture):
        def request_controls(self, exposure=None, auto_exposure=None):
            super().request_controls(exposure=exposure, auto_exposure=auto_exposure)
            if len(self.control_calls) == 1:
                self.controls_effective = None
                self.initial_level = 253

    capture = PendingCapture(initial_level=150, events=events)
    old_lock = _synth()
    persisted = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        initial_lock=old_lock,
        persist_state=lambda *args: persisted.append(args),
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S = 0.02
    service.EXPOSURE_CONTROL_VERIFY_POLL_S = 0.001
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=1)
    status = service.status()
    assert status["error"] == "manual exposure lock readback failed"
    assert status["stopped_phase"] == "converging_exposure"
    assert "exposure" not in status["metrics"]
    assert "calibrate" not in events
    assert not persisted
    assert service.current_lock is old_lock
    assert capture.controls_effective is True  # the independent rollback completed
    service.stop()


def test_control_completion_after_deadline_does_not_start_calibration(tmp_path):
    events = []

    class LateControlsCapture(FakeAutoExposureCapture):
        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            if len(self.control_calls) == 1:
                time.sleep(0.03)  # one bounded primitive can cross the overall deadline
            return super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=LateControlsCapture(initial_level=150, events=events),
        save_path=tmp_path / "unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S = 0.01
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=1)
    assert service.status()["error"] == "manual exposure lock readback failed"
    assert "exposure" not in service.status()["metrics"]
    assert "calibrate" not in events
    service.stop()


def test_cancel_waking_wait_after_deadline_is_still_cancelled(tmp_path):
    events = []

    class DelayedCancelEvent(threading.Event):
        def wait(self, timeout=None):
            self.set()
            time.sleep(0.02)  # the waiting thread resumes after its deadline
            return True

    class PendingCapture(FakeAutoExposureCapture):
        def request_controls(self, exposure=None, auto_exposure=None):
            super().request_controls(exposure=exposure, auto_exposure=auto_exposure)
            if len(self.control_calls) == 1:
                self.controls_effective = None

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=PendingCapture(initial_level=150, events=events),
        save_path=tmp_path / "unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
        on_suspend=lambda: setattr(service, "_cancel_event", DelayedCancelEvent()),
    )
    service.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S = 0.01
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=1)
    assert service.status()["phase"] == "cancelled"
    assert service.status()["stopped_phase"] == "converging_exposure"
    assert "calibrate" not in events
    service.stop()


@pytest.mark.parametrize(
    ("level", "freshness", "effective", "mode", "reason"),
    [
        (253, "fresh", False, CAMERA_AUTO_EXPOSURE_OFF, "frame_overexposed"),
        (0, "fresh", False, CAMERA_AUTO_EXPOSURE_OFF, "frame_underexposed"),
        (253, "fresh", True, CAMERA_AUTO_EXPOSURE_ON, "frame_overexposed"),
        (150, "fresh", False, CAMERA_AUTO_EXPOSURE_OFF, None),
        (253, "cached", False, CAMERA_AUTO_EXPOSURE_OFF, None),
        (253, "old_distinct", False, CAMERA_AUTO_EXPOSURE_OFF, None),
        (253, "during_request", False, CAMERA_AUTO_EXPOSURE_OFF, None),
        (253, "insufficient", False, CAMERA_AUTO_EXPOSURE_OFF, None),
    ],
)
def test_control_failure_only_reports_confirmed_fresh_severe_exposure(
    tmp_path, level, freshness, effective, mode, reason
):
    events = []

    class FailedControlsCapture(FakeAutoExposureCapture):
        def __init__(self):
            super().__init__(initial_level=150, events=events)
            self.before_request = time.monotonic() - 1.0

        def request_controls(self, exposure=None, auto_exposure=None):
            super().request_controls(exposure=exposure, auto_exposure=auto_exposure)
            if len(self.control_calls) == 1:
                self.controls_effective = effective
                self.current_auto_exposure = mode
                self.initial_level = level
                if freshness == "during_request":
                    self.during_request_ts = time.monotonic()
                    time.sleep(0.002)

        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            frame, seq, ts = super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)
            if len(self.control_calls) == 1:
                if freshness == "cached":
                    return frame, 1, self.before_request
                if freshness == "old_distinct":
                    return frame, seq, self.before_request + seq * 0.001
                if freshness == "during_request":
                    return frame, seq, self.during_request_ts + seq * 0.00001
                if freshness == "insufficient" and seq >= 4:
                    return frame, 3, self.before_request
            return frame, seq, ts

    capture = FailedControlsCapture()
    old_lock = _synth()
    persisted = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        initial_lock=old_lock,
        persist_state=lambda *args: persisted.append(args),
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=1)
    status = service.status()
    assert status["phase"] == "failed"
    assert status["error"] == "manual exposure lock readback failed"
    assert "calibrate" not in events
    assert not persisted
    assert service.current_lock is old_lock
    if reason is None:
        assert "exposure" not in status["metrics"]
    else:
        stats = check_frame_exposure(np.full((64, 64, 3), level, np.uint8))[2]
        assert status["metrics"]["exposure"] == {**stats, "reason": reason, "confirmed": True}
    service.stop()


@pytest.mark.parametrize("restore_pending_forever", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
def test_rollback_waits_independently_and_preserves_stopped_stage(tmp_path, caplog, restore_pending_forever, cancelled):

    class DelayedRestoreCapture(RestoringFakeCapture):
        def __init__(self):
            super().__init__(current_exposure=5000.0)
            self.restore_frames = 0

        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            if len(self.control_calls) == 2 and self._pending_controls is not None:
                self.restore_frames += 1
                if self.restore_frames < 5 or restore_pending_forever:
                    return np.full((64, 64, 3), 150, np.uint8), 1, 1.0
            return super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)

    def factory(**kwargs):
        class StopsAfterVerifying:
            def calibrate(self):
                kwargs["progress"]("verifying", 7, 13)
                if cancelled:
                    kwargs["cancel_event"].set()
                return CalibrationResult(ok=False, reason="stopped")

        return StopsAfterVerifying()

    capture = DelayedRestoreCapture()
    old_lock = _synth()
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        initial_lock=old_lock,
        save_path=tmp_path / "unused.npz",
        calibrator_factory=factory,
    )
    service.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S = 0.05
    service.EXPOSURE_CONTROL_VERIFY_POLL_S = 0.001
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=1)
    status = service.status()
    assert status["phase"] == ("cancelled" if cancelled else "failed")
    assert status["error"] == (None if cancelled else "stopped")
    assert status["stopped_phase"] == "verifying"
    assert status["progress"] == {"current": 7, "total": 13}
    assert capture.restore_frames >= 5
    assert capture.controls_effective is (None if restore_pending_forever else True)
    assert capture.current_exposure == 5000.0
    assert all(exposure is None for exposure, _ in capture.control_calls)
    assert service.current_lock is old_lock
    assert any("restore readback failed" in r.getMessage() for r in caplog.records) is restore_pending_forever
    service.stop()


def test_converging_phase_is_visible_and_old_lock_cannot_be_reused(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    old_lock = _synth()
    suspended = []

    class PausedCapture(FakeAutoExposureCapture):
        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            entered.set()
            assert release.wait(timeout=1)
            return super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=PausedCapture(initial_level=150),
        initial_lock=old_lock,
        save_path=tmp_path / "unused.npz",
        on_suspend=lambda: suspended.append(True),
        calibrator_factory=_stopped_calibrator_factory([]),
    )
    service._status["stopped_phase"] = "verifying"
    service.start(trigger="manual", empty_confirmed=True)
    try:
        assert entered.wait(timeout=1)
        status = service.status()
        assert suspended == [True]
        assert status["phase"] == "converging_exposure"
        assert status["stopped_phase"] is None
        assert status["progress"] == {"current": 0, "total": 5}
        assert status["phase"] in GeometryCalibrationService.ACTIVE_PHASES
        assert service.current_lock is old_lock
        with pytest.raises(ValueError):
            service.confirm_existing()
    finally:
        release.set()
        service.wait(timeout=1)
        service.stop()


def test_exposure_is_actuated_before_calibration_when_there_is_no_geometry_lock():
    """无几何锁时软件 AE 那条线整条不可达(worker `_warp_frame` 返回 (None, False)
    ⇒ `_run_ae` 一次都进不去),曝光停在开机那一刻。「棋盘被挪了、请重新标定」之后
    正好是这个状态,所以标定入口必须自己作动一次,否则白天标定永远停在曝光闸上。"""
    events = []
    capture = FakeAutoExposureCapture(events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert capture.control_calls, "过曝态下 request_controls 一次都没被调用 —— 曝光还是冻着的"
    assert any(auto == CAMERA_AUTO_EXPOSURE_ON for _exp, auto in capture.control_calls)
    # spec §2.1 实测:exposure_auto_priority=0 把积分时间钳在帧周期内,exposure_absolute
    # 只调得下、调不上(166→10000 无效)。往「更亮」的方向只能靠硬件 AE。
    assert all(
        exp is None for exp, _auto in capture.control_calls
    ), f"不许用 exposure_absolute 调亮(实测无效),实际: {capture.control_calls}"
    service.stop()


def test_exposure_convergence_is_bounded_when_the_camera_never_comes_back(caplog):
    """收不回来的相机不许把标定卡死:收敛在上限内退出,标定照样往下走,
    最后由曝光闸诚实拒绝(而不是界面永远停在 waiting_empty)。"""
    events = []
    capture = FakeAutoExposureCapture(converges=False, events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    with caplog.at_level(logging.INFO, logger="katrain.web.core.geometry_calibration_service"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True, "收敛循环没有上限 —— 标定线程挂住了"
    assert "calibrate" in events, "收敛失败之后必须继续跑标定,不能就地返回失败"
    assert service.status()["phase"] == "failed"
    # 字面上限(**故意**不拿被测常量当期望值,否则把上限改大这条断言会跟着变松,
    # 就抓不到「压根没有上限」了)。当前预算是 1 次初测 + 20 次硬件 AE 轮询 + 1 次交接后复测
    # + 5 次向下曝光抑制阶梯探测 + 1 次 finally 恢复控制 = 28 <= 30。抬 MAX_STEPS 时
    # 这个数要跟着人工确认一次,这是刻意的摩擦。
    assert capture.grab_calls <= 30, f"取帧次数没有封顶: {capture.grab_calls}"

    # 撞上限退出 = 带着**没收敛完的曝光**继续往下跑。这条路不该静默:级别必须是
    # warning,而且要说清撞的是上限。
    handover = [r for r in caplog.records if "-> manual, median now" in r.getMessage()]
    assert len(handover) == 1, f"交接那行日志没有出现: {[r.getMessage() for r in caplog.records]}"
    message = handover[0].getMessage()
    assert handover[0].levelno == logging.WARNING, f"撞上限却只是 info: {message}"
    assert "capped=True" in message, message
    assert "outcome=max_steps" in message, message
    # 钉的是关系式「真的走到上限了」,不是某个具体数 —— 上限改成别的值这条照样成立。
    cap = service.EXPOSURE_CONVERGE_MAX_STEPS
    assert f"steps={cap}/{cap}" in message, message
    service.stop()


def test_exposure_gate_probe_is_taken_after_convergence_not_before():
    """顺序判据:T3 的曝光闸探针必须取在收敛**之后**。

    两者都发生过证明不了什么 —— 顺序反了的话闸量到的还是开机冻住的那一帧,
    标定在自己的门口被拒。这里跑的是生产的 check_frame_exposure,不自写判据。"""
    events = []
    capture = FakeAutoExposureCapture(events=events)

    class GateProbingCalibrator:
        """复刻 LedGeometryCalibrator.calibrate() 开头那几行的真实形状。"""

        def __init__(self, capture, **_kwargs):
            self.capture = capture

        def calibrate(self):
            probe, _seq, _ts = self.capture.grab_fresh(settle_ms=0.0)
            ok, reason, stats = check_frame_exposure(probe)
            events.append(("gate", ok))
            if not ok:
                return CalibrationResult(ok=False, reason=reason, exposure_stats=stats)
            return CalibrationResult(ok=False, reason="stopped")

    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=GateProbingCalibrator,
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    gate_index = events.index(("gate", True))  # 闸没过就根本没有这一项 ⇒ 直接 ValueError
    control_indices = [i for i, event in enumerate(events) if event[0] == "controls"]
    assert control_indices, "一次都没作动曝光"
    assert any(i < gate_index for i in control_indices), f"曝光闸的探针取在收敛之前了: {events}"
    assert service.status()["error"] != "frame_overexposed"
    service.stop()


def test_converge_logs_both_medians_across_the_manual_handover(caplog):
    """交接前后各量一次,两个 median 并排写进 journal。

    「关回手动时驱动保不保留 AE 收敛值」本机验不了,也没有实时回读曝光值的口
    (controls_effective 是 bool,initial_exposure 是 open() 那一刻的读数)。
    两个数并排就把这条板上事实从「要专门安排一次测量」变成「跑一次标定读一行 journal」:
    接近 ⇒ 保留了;后一个跳回高位 ⇒ 弹回 default 的指纹。
    不为「弹回」造场景 —— 那是驱动行为,本机造出来的也是假的。"""
    events = []
    capture = FakeAutoExposureCapture(events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    with caplog.at_level(logging.INFO, logger="katrain.web.core.geometry_calibration_service"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    lines = [record.getMessage() for record in caplog.records]
    handover = [line for line in lines if "-> manual, median now" in line]
    assert len(handover) == 1, f"交接那行日志没有出现(或出现多次): {lines}"
    # 两个数都要真的印出来,而且都要是数 —— 只有一个数的话看不出「弹没弹回去」。
    numbers = [int(n) for n in re.findall(r"median (?:now )?(\d+)", handover[0])]
    assert len(numbers) == 2, f"这行要并排写两个 median,实际: {handover[0]}"
    assert all(120 <= number <= 170 for number in numbers), handover[0]
    # 顺利收敛这条路:级别是 info,而且要说清走了几步 —— 这两个数是用来核实
    # POLL_S/MAX_STEPS 那个 6 秒上限拍得对不对的(本机拍的,板上跑一次就知道)。
    record = next(r for r in caplog.records if "-> manual, median now" in r.getMessage())
    assert record.levelno == logging.INFO, f"顺利收敛却报了 warning: {handover[0]}"
    assert "capped=False" in handover[0], handover[0]
    assert "outcome=converged" in handover[0], handover[0]
    # 这个假相机开了硬件 AE 之后下一帧就在带内 ⇒ 第一步就该收敛。
    assert f"steps=1/{service.EXPOSURE_CONVERGE_MAX_STEPS}" in handover[0], handover[0]
    # 顺序:先有收敛开始那行,再有交接这行。
    assert lines.index(handover[0]) > next(i for i, line in enumerate(lines) if "converge: start" in line)
    # 后一个数必须来自**交接之后的一次真取帧**。光看日志里有两个数分不出「重新量了」
    # 和「把同一次的 stats 印了两遍」—— 后者永远相等,弹没弹回去照样看不出来。
    restore = max(i for i, e in enumerate(events) if e[0] == "controls" and e[1] == CAMERA_AUTO_EXPOSURE_OFF)
    assert any(
        e[0] == "grab" for e in events[restore + 1 :]
    ), f"关回手动之后一帧都没再量 —— 两个数会是同一次测量: {events}"
    service.stop()


def test_hardware_ae_is_handed_back_to_manual_even_when_convergence_raises():
    """收敛中途抛异常时,硬件 AE 不许被留在开着的状态。

    这条异常路径**不是让本次标定失败,是让下一次标定悄悄地测错**:锚点定位是差分测量
    (lit - dark),AE 连续作动会让同一颗锚点的 dark 帧和 lit 帧落在两个不同曝光上,
    污染整条链上唯一的信号来源。本次失败是响的(phase=failed),下一次测错是哑的。

    两条都要:只断言 ① 的话,一个「捕获并吞掉异常」的实现照样能过 —— 而吞掉异常会把
    一次真实的相机故障伪装成一次普通的标定失败。"""
    events = []

    class ExplodingCapture(FakeAutoExposureCapture):
        """在 AE 已经打开、正要量收敛结果的那一刻炸 —— 正好落在 ON 与 OFF 之间。

        **只炸一次**(之后恢复正常)。这一点是判据的一部分,不是省事:一直炸的话,
        「吞掉异常」的实现会在关回手动之后取 settled 那一帧时**再炸一次**,新异常照样
        进到 status 里,断言 ② 就会因为一个错误的理由变绿 —— 变异实测撞到过。
        只炸一次,吞掉异常的实现就会一路跑到底,status 里留下的是 "stopped"。"""

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.explosions = 0

        def grab_fresh(self, after_ts=None, settle_ms=150.0):
            if self._auto_on and not self.explosions:
                self.explosions += 1
                raise RuntimeError("camera exploded mid-convergence")
            return super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms)

    capture = ExplodingCapture(events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path="/tmp/unused.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    # ① AE 关回手动了 —— 不是停在 3.0 上跨到下一次标定。
    assert capture.control_calls, "一次都没作动"
    assert capture.control_calls[-1] == (
        None,
        CAMERA_AUTO_EXPOSURE_OFF,
    ), f"硬件 AE 被留在开着的状态: {capture.control_calls}"
    # ② 异常照旧往上抛,没被 finally 吃掉 —— 它只能经由 _run 的 except 进到 status 里。
    status = service.status()
    assert status["phase"] == "failed"
    assert (
        status["error"] == "camera exploded mid-convergence"
    ), f"异常被吞了,一次相机故障被伪装成普通标定失败: {status['error']}"
    assert "calibrate" not in events, "异常被吞掉之后还接着跑了标定"

    # ③ 守住上面那个「只炸一次」的前提本身。断言 ② 的**全部判别力都寄生在它身上**,
    # 而它长得恰好像一句可以顺手简化掉的条件(`and not self.explosions`)。
    # 注意这里**不能**只写 `assert capture.explosions == 1`:生产代码正确时异常会在取
    # settled 那一帧**之前**就抛出去,所以「一直炸」的假相机在这一轮里也只炸得成一次
    # —— 那条断言两种 fixture 下都是 1,挡不住任何东西。有判别力的是**再问一次**:
    # 一次性的假相机不会再炸,「一直炸」的会。
    assert capture.explosions == 1, f"这一轮该正好炸一次,实际 {capture.explosions}"
    try:
        capture.grab_fresh()
    except RuntimeError as exc:
        raise AssertionError(
            f"假相机不是一次性的 —— 它会一直炸。这样「吞掉异常」的实现会在取 settled "
            f"那一帧时再炸一次,新异常照样进 status,断言 ② 就会因为一个错误的理由变绿:{exc}"
        ) from exc
    service.stop()


def test_drift_loop_idles_while_nobody_needs_the_camera(tmp_path):
    # RK3562 实测:没在下实体棋时漂移检测仍每秒一次、每次 ~0.5 s CPU(katrain 的 31%)。
    # 只在有人用摄像头时才检测;恢复后一个周期内就会重新检测,碰歪照样能被发现。
    needed = [False]
    capture = FreshFakeCapture()
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        initial_lock=_synth(),
        drift_needed=lambda: needed[0],
    )
    monitor = MagicMock()
    monitor.update.return_value = FakeDrift(degraded=False)
    service._drift_monitor = monitor
    service._status["phase"] = "ready"
    calls_before = capture.grab_calls
    try:
        time.sleep(1.3)
        assert capture.grab_calls == calls_before
        needed[0] = True
        deadline = time.monotonic() + 2.5
        while capture.grab_calls == calls_before and time.monotonic() < deadline:
            time.sleep(0.05)
        assert capture.grab_calls > calls_before
    finally:
        service.stop()


class _FakeSelector:
    """只回一个给定的单应,或者失败。**不接受 led** —— 传进来就炸,这是结构闸的一半。"""

    def __init__(self, M=None, reason="no_board_detected", confidence=0.8):
        self.M, self.reason, self.confidence, self.calls = M, reason, confidence, []

    def calibrate(self, scenario, ctx):
        from katrain.vision.calibration_strategy import CalibrationOutcome

        assert ctx.led is None, "重定位路径绝不允许把 led 交给策略(硬规矩:LED 不为几何自动点亮)"
        self.calls.append(scenario)
        if self.M is None:
            return CalibrationOutcome(ok=False, strategy="outer_corner", reason=self.reason)
        return CalibrationOutcome(
            ok=True, M=self.M, Minv=np.linalg.inv(self.M), confidence=self.confidence, strategy="outer_corner"
        )


class _Calls:
    def __init__(self):
        self.success, self.degraded, self.suspend, self.persist = [], [], [], []


def _relocating_service(*, selector, auto_relocate=True, phase="ready", capture=None):
    calls = _Calls()
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture or FreshFakeCapture(),
        # 用 persist_state 而不是 save_path:这样「写没写盘」能直接数(不写盘是本条路的约束)
        persist_state=lambda lock, strategy, before_publish: calls.persist.append(lock),
        initial_lock=_lock(IMG_QUAD),
        on_success=calls.success.append,
        on_degraded=lambda: calls.degraded.append(True),
        on_suspend=lambda: calls.suspend.append(True),
        selector=selector,
        auto_relocate=auto_relocate,
    )
    service._status["phase"] = phase
    return service, calls


def test_drift_auto_relocates_instead_of_degrading():
    service, calls = _relocating_service(selector=_FakeSelector(M=_outer_M(IMG_QUAD + BUMP), confidence=0.77))

    service._apply_drift(FakeDrift(degraded=True))

    status = service.status()
    assert status["phase"] == "ready"  # 不进标定台
    assert len(calls.success) == 1  # 新几何经 on_success 推给识别 worker(R1)
    assert np.allclose(calls.success[0].corners, IMG_QUAD + BUMP, atol=0.5)
    assert calls.degraded == []
    assert calls.suspend == []  # PRD §2.1 R3:挂起会让守卫把对局屏换成标定台
    assert calls.persist == []  # 不写盘:磁盘上那份是 LED golden reference
    assert status["metrics"].get("relocated") == 1.0  # metrics 是 Record<string, number|null>,不放布尔
    assert status["relocate_error"] is None
    assert status["confidence"] == pytest.approx(0.77)  # 报的是这次外框法的置信度,不是旧锁的
    service.stop()


def test_drift_degrades_when_relocation_fails():
    service, calls = _relocating_service(selector=_FakeSelector(M=None, reason="no_board_detected"))

    service._apply_drift(FakeDrift(degraded=True))

    status = service.status()
    assert status["phase"] == "degraded"  # 终态与今天相同
    assert status["error"] == "board_moved"
    assert status["relocate_error"] == "no_board_detected"  # 原因放独立字段,不塞进数值型 metrics
    assert calls.degraded == [True]
    service.stop()


def test_auto_relocate_is_off_by_default(tmp_path):
    """**反向闸。** 默认关,等上板精度闸(< 0.12 格)。这条一旦变红说明有人把默认打开了。"""
    assert calibration_module.AUTO_RELOCATE_ON_DRIFT is False
    selector = _FakeSelector(M=_outer_M(IMG_QUAD + BUMP))
    service = GeometryCalibrationService(  # 不传 auto_relocate:用默认
        led=FakeLed(),
        capture=FreshFakeCapture(),
        save_path=tmp_path / "geometry.npz",
        initial_lock=_lock(IMG_QUAD),
        selector=selector,
    )
    service._status["phase"] = "ready"

    service._apply_drift(FakeDrift(degraded=True))

    assert service.status()["phase"] == "degraded"
    assert selector.calls == []  # 根本没去试
    service.stop()


@pytest.mark.parametrize("phase", ["degraded", "cancelled", "failed"])
def test_manual_relocate_works_on_a_crowded_board(phase):
    selector = _FakeSelector(M=_outer_M(IMG_QUAD + BUMP))
    service, calls = _relocating_service(selector=selector, auto_relocate=False, phase=phase)

    out = service.relocate(trigger="manual")  # **不要求空盘**

    assert out["phase"] == "ready"
    assert selector.calls[-1].name == "MANUAL_FALLBACK"
    assert len(calls.success) == 1 and calls.suspend == [] and calls.persist == []
    service.stop()


@pytest.mark.parametrize("reason", ["cancelled", "anchor_not_found:0,0"])
def test_relocation_cannot_promote_loaded_lock_after_first_calibration_stops(tmp_path, reason):
    selector = _FakeSelector(M=_outer_M(IMG_QUAD + BUMP))
    promoted = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=320.0),
        save_path=tmp_path / "geometry.npz",
        initial_lock=_lock(IMG_QUAD),
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=False, reason=reason)),
        selector=selector,
        on_success=promoted.append,
        allow_existing_reuse=False,
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True
    before = service.status()
    assert before["phase"] == ("cancelled" if reason == "cancelled" else "failed")

    with pytest.raises(ValueError, match="full calibration is required before relocation"):
        service.relocate()

    assert service.status() == before
    assert selector.calls == []
    assert promoted == []
    service.stop()


@pytest.mark.parametrize("phase", ["degraded", "cancelled", "failed"])
def test_relocation_allowed_after_full_calibration_in_opt_out_mode(tmp_path, phase):
    selector = _FakeSelector(M=_outer_M(IMG_QUAD + BUMP))
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF, current_exposure=320.0),
        save_path=tmp_path / "geometry.npz",
        initial_lock=_lock(IMG_QUAD),
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_lock(IMG_QUAD))),
        selector=selector,
        allow_existing_reuse=False,
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True
    assert service.status()["phase"] == "ready"
    if phase == "degraded":
        service._apply_drift(FakeDrift(degraded=True))
    else:
        service.calibrator_factory = _result_calibrator_factory(CalibrationResult(ok=False, reason=phase))
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True
    assert service.status()["phase"] == phase

    assert service.relocate()["phase"] == "ready"
    assert len(selector.calls) == 1
    service.stop()


@pytest.mark.parametrize("phase", ["ready", "required"])
def test_manual_relocate_refuses_outside_its_three_phases(phase):
    """ready 下会拿低精度外框锁换掉好锁;required 下会绕过「沿用上次标定」。都不许。"""
    selector = _FakeSelector(M=_outer_M(IMG_QUAD + BUMP))
    service, calls = _relocating_service(selector=selector, phase=phase)

    with pytest.raises(ValueError, match="only available after drift, cancel or failure"):
        service.relocate(trigger="manual")
    assert selector.calls == [] and calls.success == []
    service.stop()


def test_manual_relocate_reports_why_it_failed():
    service, _calls = _relocating_service(selector=_FakeSelector(M=None, reason="no_board_detected"), phase="degraded")

    with pytest.raises(ValueError, match="no_board_detected"):
        service.relocate(trigger="manual")
    assert service.status()["phase"] == "degraded"
    assert service.status()["relocate_error"] == "no_board_detected"
    service.stop()


def test_manual_relocate_refuses_an_ambiguous_orientation():
    """盘转了约 45°:relock 分不清朝向 ⇒ 当失败,不猜(PRD §2.1 R2)。"""
    import cv2

    square = np.array([[100, 100], [900, 100], [900, 900], [100, 900]], np.float32)
    c, th = np.array([500.0, 500.0]), np.deg2rad(45)
    R = np.array([[np.cos(th), -np.sin(th)], [np.sin(th), np.cos(th)]])
    turned = ((square - c) @ R.T + c).astype(np.float32)
    service, calls = _relocating_service(
        selector=_FakeSelector(M=cv2.getPerspectiveTransform(turned, DST)), phase="degraded"
    )
    service.current_lock = _lock(square)

    with pytest.raises(ValueError, match="orientation_ambiguous"):
        service.relocate(trigger="manual")
    assert calls.success == []
    service.stop()


def test_manual_relocate_refuses_while_a_calibration_runs():
    service, _calls = _relocating_service(selector=_FakeSelector(M=_outer_M(IMG_QUAD + BUMP)), phase="degraded")
    release = threading.Event()
    service._thread = threading.Thread(target=release.wait, daemon=True)  # 造「正在标定」:只看线程活没活
    service._thread.start()
    try:
        with pytest.raises(CalibrationBusy):
            service.relocate(trigger="manual")
    finally:
        release.set()
        service._thread.join(timeout=2)
    service.stop()


class _BlockingSelector(_FakeSelector):
    """外框检测「正在跑」:进来就停住,等测试放行。用来在**真的** relocate 窗口里戳别的入口。"""

    def __init__(self, M):
        super().__init__(M=M)
        self.entered, self.release = threading.Event(), threading.Event()

    def calibrate(self, scenario, ctx):
        self.entered.set()
        self.release.wait(timeout=5)
        return super().calibrate(scenario, ctx)


def test_start_reuse_and_a_second_relocate_are_refused_while_a_real_relocation_runs():
    """互斥要覆盖**整个**窗口 —— 在线程里真跑一次 relocate,卡在外框检测里,再去按别的键。
    (只把 `_relocating` 手动设成 True 的测试证明不了「从占住到结果落定」。)"""
    selector = _BlockingSelector(M=_outer_M(IMG_QUAD + BUMP))
    service, _calls = _relocating_service(selector=selector, phase="failed")
    worker = threading.Thread(target=service.relocate, kwargs={"trigger": "manual"}, daemon=True)
    worker.start()
    assert selector.entered.wait(timeout=2)
    try:
        with pytest.raises(CalibrationBusy):
            service.start(trigger="manual", empty_confirmed=True)
        # confirm_existing 走 ValueError:/confirm-existing 只把 ValueError 映射成 409(geometry.py:146)
        with pytest.raises(ValueError, match="relocation in progress"):
            service.confirm_existing()
        with pytest.raises(CalibrationBusy):
            service.relocate(trigger="manual")
    finally:
        selector.release.set()
        worker.join(timeout=5)
    assert service.status()["phase"] == "ready"
    service.stop()


def test_ready_is_not_published_before_the_new_lock_is_delivered():
    """先交付、后发布:on_success 还没回来时,status() 不许说 ready,current_lock / revision 不许换。"""
    service, _calls = _relocating_service(selector=_FakeSelector(M=_outer_M(IMG_QUAD + BUMP)), phase="degraded")
    old_lock, old_revision = service.current_lock, service.status()["geometry_revision"]
    entered, release = threading.Event(), threading.Event()

    def slow_delivery(_lock):
        entered.set()
        release.wait(timeout=5)

    service.on_success = slow_delivery
    worker = threading.Thread(target=service.relocate, kwargs={"trigger": "manual"}, daemon=True)
    worker.start()
    assert entered.wait(timeout=2)
    try:
        status = service.status()
        assert status["phase"] == "degraded"
        assert status["geometry_revision"] == old_revision
        assert service.current_lock is old_lock
        # 互斥覆盖的是**交付那一半**,不只是外框检测那一半:on_success 还卡着的时候,
        # start / confirm_existing 也必须被当前这轮重定位挡住。
        with pytest.raises(CalibrationBusy):
            service.start(trigger="manual", empty_confirmed=True)
        with pytest.raises(ValueError, match="relocation in progress"):
            service.confirm_existing()
    finally:
        release.set()
        worker.join(timeout=5)
    assert service.status()["phase"] == "ready"
    assert service.current_lock is not old_lock
    service.stop()


class _CameraDropsOnFourthGrab(FreshFakeCapture):
    """前三次取帧正常(给外框检测),第四次(重建漂移基准)掉线。"""

    def grab_fresh(self, settle_ms=0.0):
        if self.grab_calls >= 3:
            self.grab_calls += 1
            raise RuntimeError("camera dropped")
        return super().grab_fresh(settle_ms=settle_ms)


def test_a_camera_that_drops_while_rearming_drift_is_a_clean_failure():
    """重建漂移基准时相机掉线:干净的失败(400 + 原因),不是 500,也不发布新锁。"""
    service, calls = _relocating_service(
        selector=_FakeSelector(M=_outer_M(IMG_QUAD + BUMP)), phase="degraded", capture=_CameraDropsOnFourthGrab()
    )
    with pytest.raises(ValueError, match="drift_setup_failed"):
        service.relocate(trigger="manual")
    assert service.status()["phase"] == "degraded"
    assert service.status()["relocate_error"] == "drift_setup_failed"
    assert calls.success == []
    service.stop()


class _StalledCamera(FreshFakeCapture):
    """卡住的相机:grab_fresh 超时后退回同一帧旧图(同一个 seq),而不是 None —— camera.py 的真实行为。"""

    def grab_fresh(self, settle_ms=0.0):
        self.grab_calls += 1
        return np.zeros((32, 32, 3), np.uint8), 7, 1.0


def test_manual_relocate_refuses_when_the_camera_is_not_ready():
    """掉线时 grab_fresh 退回的是挪动之前的旧图:拿它对齐会把旧位置当成新位置,还报 ready。"""
    selector = _FakeSelector(M=_outer_M(IMG_QUAD + BUMP))
    service, calls = _relocating_service(selector=selector, phase="degraded", capture=FreshFakeCapture(connected=False))
    with pytest.raises(ValueError, match="camera is not ready"):
        service.relocate(trigger="manual")
    assert service.status()["phase"] == "degraded"
    assert selector.calls == [] and calls.success == []
    service.stop()


def test_relocation_refuses_a_stalled_camera_instead_of_aligning_to_its_stale_frame():
    """连着但卡住的相机:三次 grab_fresh 都是同一个 seq。去重之后只剩那一帧旧图(可能早于碰动)——
    拿它对齐会把旧位置报成 ready。健康的相机三次必是三帧新图 ⇒ 少于两帧就拒绝,选择器都不许调。"""
    seen = []

    class _CountingSelector(_FakeSelector):
        def calibrate(self, scenario, ctx):
            seen.append(len(ctx.frames))
            return super().calibrate(scenario, ctx)

    service, calls = _relocating_service(
        selector=_CountingSelector(M=_outer_M(IMG_QUAD + BUMP)), phase="degraded", capture=_StalledCamera()
    )
    with pytest.raises(ValueError, match="camera_stalled"):
        service.relocate(trigger="manual")
    assert seen == []
    assert calls.success == []
    assert service.status()["phase"] == "degraded"
    assert service.status()["relocate_error"] == "camera_stalled"
    service.stop()


def test_a_stale_drift_result_does_not_undo_a_fresh_relocation():
    """漂移线程拿着它那一轮开头缓存的旧 monitor;这期间手动对齐已换了新锁 ⇒ 旧结论作废,不许把新锁降级。"""
    service, calls = _relocating_service(
        selector=_FakeSelector(M=_outer_M(IMG_QUAD + BUMP)), auto_relocate=False, phase="degraded"
    )
    stale_monitor = object()
    service.relocate(trigger="manual")

    service._apply_drift(FakeDrift(degraded=True), monitor=stale_monitor)

    assert service.status()["phase"] == "ready"
    assert calls.degraded == []
    service.stop()


def test_a_relocation_that_cannot_be_delivered_does_not_claim_ready():
    """新锁交不到识别 worker(on_success 抛错):不许停在 ready —— 降级,并说清原因。"""
    service, calls = _relocating_service(selector=_FakeSelector(M=_outer_M(IMG_QUAD + BUMP)), phase="degraded")

    def boom(_lock):
        raise RuntimeError("worker gone")

    old_lock, old_revision = service.current_lock, service.status()["geometry_revision"]
    service.on_success = boom
    with pytest.raises(ValueError, match="delivery_failed"):
        service.relocate(trigger="manual")
    assert service.status()["phase"] == "degraded"
    assert service.status()["relocate_error"] == "delivery_failed"
    assert service.current_lock is old_lock  # 没交付的锁不许留在服务里
    assert service.status()["geometry_revision"] == old_revision
    assert calls.degraded == [True]
    service.stop()


class _RaisingSelector:
    """外框检测本身炸了(比如 cv2.error):不是「没找到盘」那种干净的 ok=False。"""

    def calibrate(self, scenario, ctx):
        raise RuntimeError("boom")


def test_auto_relocate_survives_a_non_calibration_exception():
    """选择器抛出的不是 CalibrationOutcome(ok=False),而是货真价实的异常(cv2.error 等):
    这条路今天只接 (CalibrationBusy, ValueError),别的异常会从 _apply_drift 漏到 _drift_loop
    的 `except Exception: sleep(0.1)`,服务停在 ready 上、每秒静默重试、对一块已经歪了的盘
    继续按旧几何识别。必须落到 degraded,并把异常类型记进 relocate_error。"""
    service, calls = _relocating_service(selector=_RaisingSelector())

    service._apply_drift(FakeDrift(degraded=True))

    status = service.status()
    assert status["phase"] == "degraded"
    assert calls.degraded == [True]
    assert status["relocate_error"] == "relocate_error:RuntimeError"
    service.stop()


def test_relocation_replaces_stale_led_run_metrics():
    """LED 标定留下的 inlier_count/rms_residual 描述的是旧锁;重定位后继续挂着会让界面把
    早已作废的「13/13 · RMS …」当成这把新锁的成绩单。metrics 必须是替换,不是合并。"""
    service, calls = _relocating_service(selector=_FakeSelector(M=_outer_M(IMG_QUAD + BUMP)), phase="degraded")
    service._status["metrics"] = {"inlier_count": 13, "rms_residual": 0.4}

    service.relocate(trigger="manual")

    assert service.status()["metrics"] == {"relocated": 1.0}
    service.stop()


def test_a_relocation_delivery_failure_survives_a_raising_on_degraded():
    """on_degraded 本身再炸一次(和 _run 里 LegacyPublishRollbackError 分支同一个套路):
    不许把「delivery_failed」这个真原因吞掉,也不许让 on_degraded 的异常逃成 500。"""
    service, calls = _relocating_service(selector=_FakeSelector(M=_outer_M(IMG_QUAD + BUMP)), phase="degraded")

    def boom_delivery(_lock):
        raise RuntimeError("worker gone")

    def boom_degraded():
        raise RuntimeError("degraded callback exploded")

    service.on_success = boom_delivery
    service.on_degraded = boom_degraded
    with pytest.raises(ValueError, match="delivery_failed"):
        service.relocate(trigger="manual")
    assert service.status()["phase"] == "degraded"
    assert service.status()["relocate_error"] == "delivery_failed"
    service.stop()


def test_start_clears_a_stale_relocate_error(tmp_path):
    """一次失败的 relocate 写过 relocate_error 之后又跑了一次正常标定:陈旧的原因不该继续
    挂在 status 里,让界面把这次成功的标定误读成还带着上一轮的重定位失败原因。"""
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FreshFakeCapture(),
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=lambda **kwargs: ResultCalibrator(CalibrationResult(ok=True, lock=_synth()), **kwargs),
    )
    service._status["relocate_error"] = "no_board_detected"

    service.start(trigger="manual", empty_confirmed=True)

    assert service.status()["relocate_error"] is None
    service.wait(timeout=2)
    service.stop()


def test_confirm_existing_refuses_a_moved_lock_after_recalibration_is_cancelled(tmp_path):
    """degraded → 重新标定 → 取消 把 phase 落到 cancelled(可沿用),但 current_lock 仍是挪动前那把。
    沿用它 = 绕过 test_confirm_existing_cannot_override_degraded_state 守的那条。"""
    promoted = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FreshFakeCapture(),
        save_path=tmp_path / "geometry.npz",
        initial_lock=_synth(),
        on_success=promoted.append,
        on_degraded=lambda: None,
    )
    service._status["phase"] = "ready"
    service._apply_drift(FakeDrift(degraded=True))
    assert service.status()["lock_moved"] is True
    service._status["phase"] = "cancelled"  # start() 不清 lock_moved;取消只改 phase

    with pytest.raises(ValueError, match="no longer matches the moved board"):
        service.confirm_existing()
    assert promoted == []
    service.stop()


def test_calibration_seeds_guidance_score_ignoring_failed_batch_entries(tmp_path):
    seeded = []
    attempts = (
        {"row": 3, "col": 3, "ok": False, "score": 0.0, "batch": True},
        {"row": 3, "col": 15, "ok": True, "score": 18000.0},
        {"row": 15, "col": 3, "ok": True, "score": 22000.0},
        {"row": 15, "col": 15, "ok": True, "score": 20000.0},
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=FreshFakeCapture(),
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=lambda **kwargs: ResultCalibrator(
            CalibrationResult(ok=True, lock=_synth(), attempts=attempts), **kwargs
        ),
        on_guidance_seeded=lambda score, scale: seeded.append((score, scale)),
    )
    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=2) is True
    assert seeded and seeded[0][0] == pytest.approx(20000.0)
    service.stop()


def test_live_five_point_batch_recovers_from_blob_too_large_and_lighting_interruption(tmp_path):
    board = cv2.imread(str(Path(__file__).parent / "data" / "rk3562_empty_board_20261013.jpg"))
    physical_quad = find_visible_grid(board)
    physical_h = cv2.getPerspectiveTransform(
        np.float32([[0, 0], [18, 0], [18, 18], [0, 18]]),
        physical_quad[[3, 0, 1, 2]],
    )
    shows = []
    overexpose_injected = False

    class BatchLed(FakeLed):
        current = None
        active = ()
        rgb = (0, 0, 0)

        def clear(self, *, strict=False):
            self.current = None
            self.active = ()
            return super().clear(strict=strict)

        def set_rgb_points(self, points, *, strict=False):
            self.active = tuple((p["row"], p["col"]) for p in points)
            self.current = self.active[0]
            self.rgb = tuple(points[0]["rgb"])
            shows.append((self.active, self.rgb))
            return {"ok": True, "shown_at": time.monotonic(), "errors": []}

    class RecoveryCapture(_LogicalBoardCapture):
        def grab_fresh(self, **kwargs):
            nonlocal overexpose_injected
            frame, seq, ts = super().grab_fresh(**kwargs)
            if not overexpose_injected and service.status()["phase"] == "flashing_corners" and led.current is None:
                overexpose_injected = True
                return np.full_like(board, 255), seq, ts
            if led.current is not None:
                radius = 28 if led.rgb[1] >= 200 else 5
                for row, col in led.active:
                    x, y = cv2.perspectiveTransform(np.float32([[[col, row]]]), physical_h)[0, 0]
                    cv2.circle(frame, (round(x), round(y)), radius, (40, 255, 40), -1)
            return frame, seq, ts

    led = BatchLed()
    capture = RecoveryCapture(board)

    def factory(**kwargs):
        calibrator = FivePointLedGeometryCalibrator(**kwargs)
        calibrator._build_lock = lambda fit, frames, detected, attempts: _synth()
        return calibrator

    service = GeometryCalibrationService(
        led=led,
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=factory,
    )
    capture.status = service.status
    service._converge_exposure = lambda **_kwargs: None
    service._prepare_drift_monitor = lambda _lock: None
    service._persist_legacy = lambda _lock: None

    try:
        service.start(trigger="manual", empty_confirmed=True)
        deadline = time.monotonic() + 3
        while service.status()["phase"] != "lighting_paused" and time.monotonic() < deadline:
            time.sleep(0.01)
        assert service.status()["phase"] == "lighting_paused"
        assert service.status()["pause_reason"] == "frame_overexposed"
        assert shows == []

        service.recheck_lighting()
        assert service.wait(timeout=3) is True
        status = service.status()
        assert status["phase"] == "ready", status
        assert shows == [(FIVE_POINT_ANCHORS, (0, 255, 0)), (FIVE_POINT_ANCHORS, (0, 128, 0))]
        assert len(status["detected_anchors"]) == 5
    finally:
        service.stop()


def _render_grid_frame(
    surround_level: int, cell_level: int, line_level: int, *, glare_patch: bool = False
) -> np.ndarray:
    frame = np.full((360, 640, 3), surround_level, np.uint8)
    x0, y0, size = 210, 70, 220
    frame[y0 : y0 + size, x0 : x0 + size] = cell_level
    if glare_patch:
        frame[130:230, 270:370] = 255
    line_color = (int(line_level), int(line_level), int(line_level))
    for i in range(19):
        px = round(x0 + i * (size - 1) / 18.0)
        py = round(y0 + i * (size - 1) / 18.0)
        cv2.line(frame, (px, y0), (px, y0 + size - 1), line_color, 2)
        cv2.line(frame, (x0, py), (x0 + size - 1, py), line_color, 2)
    return frame


class _SuppressibleOverexposureCapture(FakeCapture):
    def __init__(
        self,
        *,
        ae_frame_fn=None,
        manual_frame_fn=None,
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_OFF,
        current_exposure=None,
        reject_exposure: bool | float = False,
        reject_all_manual_recovery: bool = False,
        fail_best_reapply: bool = False,
        on_control=None,
        lock_exposure_strict: bool = False,
    ):
        self.ae_frame_fn = ae_frame_fn or (lambda: np.full((64, 64, 3), 240, np.uint8))
        self.manual_frame_fn = manual_frame_fn or (lambda _exp: self.ae_frame_fn())
        self.current_auto_exposure = current_auto_exposure
        self.current_exposure = current_exposure
        self.controls_effective = True
        self.reject_exposure = reject_exposure
        self.reject_all_manual_recovery = reject_all_manual_recovery
        self.fail_best_reapply = fail_best_reapply
        self.on_control = on_control
        self.lock_exposure_strict = lock_exposure_strict
        self.control_calls = []
        self.grab_calls = 0
        self.seq = 0
        self.ts = 0.0
        self._pending_controls = None
        self._saw_rejected_exposure = False
        self._applied_exposures = set()
        self._suppressed_active = current_exposure is not None
        self.strict_relock_violations = []

    def is_connected(self):
        return True

    def request_controls(self, exposure=None, auto_exposure=None):
        self.control_calls.append((exposure, auto_exposure))
        if (
            self.lock_exposure_strict
            and self._suppressed_active
            and auto_exposure == CAMERA_AUTO_EXPOSURE_OFF
            and exposure is None
        ):
            self.strict_relock_violations.append((exposure, auto_exposure))
            raise AssertionError("unexpected (None, CAMERA_AUTO_EXPOSURE_OFF) relock while suppressed")
        self._pending_controls = (exposure, auto_exposure)
        self.controls_effective = None
        if self.on_control is not None:
            self.on_control(exposure, auto_exposure)

    def _is_rejected_exposure(self, exposure: float) -> bool:
        if isinstance(self.reject_exposure, bool):
            if self.reject_exposure:
                return True
        elif float(exposure) == float(self.reject_exposure):
            return True
        if self.fail_best_reapply and float(exposure) in self._applied_exposures:
            return True
        return False

    def grab_fresh(self, after_ts=None, settle_ms=0.0, **_kwargs):
        self.grab_calls += 1
        cutoff = time.monotonic() if after_ts is None else after_ts
        self.seq += 1
        self.ts = max(self.ts, cutoff + settle_ms / 1000.0) + 0.001
        if self._pending_controls is not None:
            exposure, auto_exposure = self._pending_controls
            self._pending_controls = None
            if exposure is not None:
                if self._is_rejected_exposure(float(exposure)):
                    self._saw_rejected_exposure = True
                    self.controls_effective = False
                    self._suppressed_active = False
                else:
                    if auto_exposure is not None:
                        self.current_auto_exposure = auto_exposure
                    self.current_exposure = float(exposure)
                    self._applied_exposures.add(float(exposure))
                    self.controls_effective = True
                    self._suppressed_active = True
            elif auto_exposure == CAMERA_AUTO_EXPOSURE_OFF:
                if self.reject_all_manual_recovery and self._saw_rejected_exposure:
                    self.controls_effective = False
                    self._suppressed_active = False
                else:
                    self.current_auto_exposure = CAMERA_AUTO_EXPOSURE_OFF
                    self.controls_effective = True
            elif auto_exposure == CAMERA_AUTO_EXPOSURE_ON:
                self.current_auto_exposure = CAMERA_AUTO_EXPOSURE_ON
                self.current_exposure = None
                self.controls_effective = True
                self._suppressed_active = False
            else:
                self.current_auto_exposure = auto_exposure
                self.controls_effective = True
        if self.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON or self.current_exposure is None:
            frame = self.ae_frame_fn()
        else:
            frame = self.manual_frame_fn(self.current_exposure)
        return (None if frame is None else frame.copy()), self.seq, self.ts


def test_converge_triggers_software_suppression_when_hardware_ae_stays_overexposed(tmp_path, caplog):
    persisted = []

    def persist_state(lock, strategy, before_publish):
        before_publish()
        persisted.append((lock, strategy))

    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((64, 64, 3), 240, np.uint8),
        manual_frame_fn=lambda exp: np.full((64, 64, 3), 150 if exp is not None and exp <= 50 else 240, np.uint8),
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        persist_state=persist_state,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
        restore_auto_exposure_on_success=True,
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    with caplog.at_level(logging.INFO, logger="katrain.web.core.geometry_calibration_service"):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    status = service.status()
    assert status["phase"] == "ready", status
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
    assert len(persisted) == 1
    assert persisted[0][1] == "hardware_auto_then_lock"
    suppress_lines = [r.getMessage() for r in caplog.records if "suppress" in r.getMessage()]
    assert suppress_lines
    for line in suppress_lines:
        assert "-> manual, median now" not in line
        assert "converge: start" not in line
    handover_lines = [r.getMessage() for r in caplog.records if "-> manual, median now" in r.getMessage()]
    assert len(handover_lines) == 1
    service.stop()


def test_converge_never_suppresses_when_underexposed(tmp_path):
    events = []
    capture = FakeAutoExposureCapture(converges=False, initial_level=95, events=events)
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_stopped_calibrator_factory(events),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert "calibrate" in events
    assert all(exp is None for exp, _ in capture.control_calls)
    service.stop()


def test_converge_suppresses_high_clip_even_when_whole_median_in_band(tmp_path):
    def hotspot_frame():
        frame = np.full((64, 64, 3), 160, np.uint8)
        frame[:32, :32] = 255
        return frame

    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=hotspot_frame,
        manual_frame_fn=lambda exp: (
            np.full((64, 64, 3), 150, np.uint8) if exp is not None and exp <= 50 else hotspot_frame()
        ),
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert capture.current_exposure == 50.0
    assert any(exp == 50.0 and auto == CAMERA_AUTO_EXPOSURE_MANUAL for exp, auto in capture.control_calls)
    service.stop()


def test_wait_stable_auto_suppresses_board_roi_overexposure_and_second_converge_preserves_it(tmp_path, caplog):
    phases = []

    class LiveReadyCalibrator:
        def __init__(self, *, progress, **_kwargs):
            self.progress = progress

        def configure_live(self, *, before_capture, frame_guard, anchor_roi, on_lighting):
            self.before_capture = before_capture

        def calibrate(self):
            phases.append("calibrate")
            return CalibrationResult(ok=True, lock=_synth())

    glare_frame = _render_grid_frame(125, 242, 205, glare_patch=True)
    clean_frame = _render_grid_frame(85, 155, 110, glare_patch=False)
    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: glare_frame,
        manual_frame_fn=lambda exp: clean_frame if exp is not None and exp <= 50 else glare_frame,
        lock_exposure_strict=True,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=LiveReadyCalibrator,
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0
    real_progress = service._progress

    def track_progress(phase, current, total):
        phases.append(phase)
        real_progress(phase, current, total)

    service._progress = track_progress
    real_wait_lighting = service._wait_lighting

    def fail_if_lighting_paused(*args, **kwargs):
        phases.append("lighting_paused")
        return real_wait_lighting(*args, **kwargs)

    service._wait_lighting = fail_if_lighting_paused

    try:
        with caplog.at_level(logging.INFO, logger="katrain.web.core.geometry_calibration_service"):
            service.start(trigger="manual", empty_confirmed=True)
            assert service.wait(timeout=5) is True

        status = service.status()
        assert status["phase"] == "ready", status
        assert "lighting_paused" not in phases
        assert capture.current_exposure == 50.0
        assert capture.strict_relock_violations == []
        first_suppress_idx = max(i for i, (exp, _auto) in enumerate(capture.control_calls) if exp == 50.0)
        assert (None, CAMERA_AUTO_EXPOSURE_OFF) not in capture.control_calls[first_suppress_idx + 1 :]
        assert any("geometry exposure keep-suppressed:" in r.getMessage() for r in caplog.records)
    finally:
        service.stop()


def test_suppression_restores_verified_manual_lock_when_driver_rejects_exposure_write(tmp_path):
    class LiveNoFlashCalibrator:
        def __init__(self, **_kwargs):
            pass

        def configure_live(self, **_kwargs):
            pass

        def calibrate(self):
            raise AssertionError("should pause on lighting_paused before flashing")

    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((360, 640, 3), 254, np.uint8),
        reject_exposure=True,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=LiveNoFlashCalibrator,
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    try:
        service.start(trigger="manual", empty_confirmed=True)
        deadline = time.monotonic() + 3.0
        while service.status()["phase"] != "lighting_paused" and time.monotonic() < deadline:
            time.sleep(0.01)

        status = service.status()
        assert status["phase"] == "lighting_paused", status
        assert status["pause_reason"] == "frame_overexposed"
        assert any(exp is not None for exp, _ in capture.control_calls)
        assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_OFF)
        assert capture.controls_effective is True
        assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
    finally:
        service.stop()


def test_suppression_raises_when_manual_recovery_fails_completely(tmp_path, caplog):
    class TrackingLed(FakeLed):
        flashes = 0

        def set_rgb_points(self, *_args, **_kwargs):
            self.flashes += 1
            return {"ok": True, "shown_at": time.monotonic(), "errors": []}

    persisted = []

    def persist_state(*args):
        persisted.append(args)

    # Subcase A: _suppress_overexposure hits reject_exposure + reject_all_manual_recovery -> failed
    led_a = TrackingLed()
    capture_a = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((360, 640, 3), 254, np.uint8),
        reject_exposure=True,
        reject_all_manual_recovery=True,
    )
    service_a = GeometryCalibrationService(
        led=led_a,
        capture=capture_a,
        persist_state=persist_state,
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
    )
    service_a.EXPOSURE_CONVERGE_POLL_S = 0.0
    service_a.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S = 0.05
    service_a.EXPOSURE_CONTROL_VERIFY_POLL_S = 0.001

    service_a.start(trigger="manual", empty_confirmed=True)
    assert service_a.wait(timeout=5) is True
    status_a = service_a.status()
    assert status_a["phase"] == "failed", status_a
    assert status_a["error"] == "manual exposure lock readback failed"
    assert service_a._suppressed_exposure is None
    assert led_a.flashes == 0
    assert not persisted
    service_a.stop()

    # Subcase B: Branch 1 where _verify_manual_exposure_lock fails, re-apply fails,
    # and _recover_clean_manual_controls(..., fallback=None) returns ok=False -> clears & raises
    class Branch1FailCalibrator:
        def __init__(self, **_kwargs):
            self.pass_count = 0

        def configure_live(self, **_kwargs):
            pass

        def calibrate(self):
            raise AssertionError("must fail in Branch 1 before calibrate()")

    led_b = TrackingLed()
    grid_good = _render_grid_frame(85, 155, 110)
    grid_bright = _render_grid_frame(245, 250, 220)
    calls_b = []
    converge_calls = [0]

    capture_b = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: grid_bright,
        manual_frame_fn=lambda exp: grid_good if exp is not None and exp <= 50 else grid_bright,
        on_control=lambda exp, auto: calls_b.append((converge_calls[0], exp, auto)),
    )
    service_b = GeometryCalibrationService(
        led=led_b,
        capture=capture_b,
        persist_state=persist_state,
        calibrator_factory=Branch1FailCalibrator,
    )
    service_b.EXPOSURE_CONVERGE_POLL_S = 0.0
    service_b.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S = 0.05
    service_b.EXPOSURE_CONTROL_VERIFY_POLL_S = 0.001

    # Flip capture to wrong mode + total rejection right when Pass-2 starts
    real_converge = service_b._converge_exposure

    def tamper_before_pass2(*args, **kwargs):
        converge_calls[0] += 1
        if converge_calls[0] == 2:
            capture_b.current_auto_exposure = CAMERA_AUTO_EXPOSURE_ON
            capture_b.ae_frame_fn = lambda: grid_good
            capture_b.reject_exposure = True
            capture_b.reject_all_manual_recovery = True
        return real_converge(*args, **kwargs)

    service_b._converge_exposure = tamper_before_pass2
    service_b.start(trigger="manual", empty_confirmed=True)
    assert service_b.wait(timeout=5) is True
    status_b = service_b.status()
    assert status_b["phase"] == "failed", status_b
    assert status_b["error"] == "manual exposure lock readback failed"
    assert service_b._suppressed_exposure is None
    assert any(pass_idx == 2 and exp == 50.0 for pass_idx, exp, _auto in calls_b)
    assert led_b.flashes == 0
    assert not persisted
    service_b.stop()

    # Subcase C: Branch 1 where _verify_manual_exposure_lock fails, re-apply fails,
    # and _recover_clean_manual_controls(..., fallback=None) returns (None, True, None)
    # -> clears self._suppressed_exposure = None and falls through to normal convergence
    # (MUST NOT log "geometry exposure keep-suppressed:" and MUST NOT raise RuntimeError)
    capture_c = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((64, 64, 3), 150, np.uint8),
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_ON,
        current_exposure=50.0,
        reject_exposure=True,
        reject_all_manual_recovery=False,
    )
    service_c = GeometryCalibrationService(
        led=TrackingLed(),
        capture=capture_c,
        save_path=tmp_path / "c.npz",
    )
    service_c._suppressed_exposure = 50.0
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="katrain.web.core.geometry_calibration_service"):
        service_c._converge_exposure()

    assert service_c._suppressed_exposure is None
    assert capture_c.controls_effective is True
    assert capture_c.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
    assert not any("geometry exposure keep-suppressed:" in r.getMessage() for r in caplog.records)
    assert any("geometry exposure lock:" in r.getMessage() for r in caplog.records)
    service_c.stop()


def test_suppression_overshoot_restores_best_valid_step(tmp_path):
    def _frame_with_median_and_clip(median_val: int, clip_frac: float) -> np.ndarray:
        frame = np.full((64, 64, 3), median_val, np.uint8)
        small_pixels = 256
        clip_small = round(clip_frac * small_pixels)
        for idx in range(clip_small):
            r = (idx // 16) * 4
            c = (idx % 16) * 4
            frame[r : r + 4, c : c + 4] = 255
        return frame

    # Subcase (a): 100 -> 215 (clip=0.12) [hard-valid], 50 -> 55 [under], 75 -> 58 [under], 88 -> 200 (clip=0.05)
    # -> chooses 88.0
    frames_a = {
        100.0: _frame_with_median_and_clip(215, 0.12),
        50.0: np.full((64, 64, 3), 55, np.uint8),
        75.0: np.full((64, 64, 3), 58, np.uint8),
        88.0: _frame_with_median_and_clip(200, 0.05),
    }
    cap_a = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((64, 64, 3), 252, np.uint8),
        manual_frame_fn=lambda exp: frames_a[float(exp)],
    )
    svc_a = GeometryCalibrationService(led=FakeLed(), capture=cap_a, save_path=tmp_path / "a.npz")
    res_a = svc_a._suppress_overexposure(
        cap_a.grab_fresh, cap_a.request_controls, initial_metrics=ExposureMetrics(252.0, 1.0)
    )
    assert res_a.succeeded is True
    assert res_a.reason == "best_valid"
    assert res_a.applied_exposure == 88.0
    assert cap_a.current_exposure == 88.0
    assert svc_a._suppressed_exposure == 88.0
    svc_a.stop()

    # Subcase (b): re-apply distinct from final step:
    # 100 -> 215 (clip=0.05) [hard-valid], 50 -> 25 [hard-invalid], 75 -> 30, 88 -> 32
    # -> current_applied=88.0 != best_exposure=100.0 -> re-applies 100.0
    frames_b = {
        100.0: _frame_with_median_and_clip(215, 0.05),
        50.0: np.full((64, 64, 3), 25, np.uint8),
        75.0: np.full((64, 64, 3), 30, np.uint8),
        88.0: np.full((64, 64, 3), 32, np.uint8),
    }
    cap_b = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((64, 64, 3), 252, np.uint8),
        manual_frame_fn=lambda exp: frames_b[float(exp)],
    )
    svc_b = GeometryCalibrationService(led=FakeLed(), capture=cap_b, save_path=tmp_path / "b.npz")
    res_b = svc_b._suppress_overexposure(
        cap_b.grab_fresh, cap_b.request_controls, initial_metrics=ExposureMetrics(252.0, 1.0)
    )
    assert res_b.succeeded is True
    assert res_b.reason == "best_valid"
    assert res_b.applied_exposure == 100.0
    assert cap_b.current_exposure == 100.0
    assert svc_b._suppressed_exposure == 100.0
    assert [exp for exp, _ in cap_b.control_calls][-1] == 100.0
    svc_b.stop()

    # Subcase (c): overshoot with NO hard-valid step:
    # 100 -> 252 [hard-invalid over], <= 99 -> 25 [hard-invalid under]
    # -> restores last_over_verified=100.0 and updates final_metrics to restored 252 frame
    cap_c = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((64, 64, 3), 252, np.uint8),
        manual_frame_fn=lambda exp: np.full((64, 64, 3), 252 if exp >= 100 else 25, np.uint8),
    )
    svc_c = GeometryCalibrationService(led=FakeLed(), capture=cap_c, save_path=tmp_path / "c.npz")
    res_c = svc_c._suppress_overexposure(
        cap_c.grab_fresh, cap_c.request_controls, initial_metrics=ExposureMetrics(252.0, 1.0)
    )
    assert res_c.succeeded is False
    assert res_c.applied_exposure is None
    assert svc_c._suppressed_exposure is None
    assert cap_c.current_exposure == 100.0
    assert res_c.final_metrics is not None
    assert res_c.final_metrics.whole_median == pytest.approx(252.0)
    svc_c.stop()
    # Subcase (d): fail_best_reapply=True cleanly restores verified manual mode via fallback
    cap_d = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((64, 64, 3), 252, np.uint8),
        manual_frame_fn=lambda exp: frames_b[float(exp)],
        fail_best_reapply=True,
    )
    svc_d = GeometryCalibrationService(led=FakeLed(), capture=cap_d, save_path=tmp_path / "d.npz")
    res_d = svc_d._suppress_overexposure(
        cap_d.grab_fresh, cap_d.request_controls, initial_metrics=ExposureMetrics(252.0, 1.0)
    )
    assert res_d.succeeded is False
    assert res_d.reason == "controls_rejected"
    assert cap_d.controls_effective is True
    assert cap_d.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
    assert svc_d._suppressed_exposure is None
    svc_d.stop()


@pytest.mark.parametrize("recovers", [True, False])
def test_mid_flash_overexposure_auto_suppresses_once_before_lighting_paused(tmp_path, recovers):
    grid_ok = _render_grid_frame(125, 160, 115)
    overexposed = np.full((360, 640, 3), 254, np.uint8)
    spike_active = {"on": False}

    class MidFlashCalibrator:
        def __init__(self, **_kwargs):
            self.on_lighting = None
            self.before_capture = None
            self.attempts = 0

        def configure_live(self, *, before_capture, frame_guard, anchor_roi, on_lighting):
            self.before_capture = before_capture
            self.on_lighting = on_lighting

        def calibrate(self):
            self.attempts += 1
            if self.attempts == 1:
                spike_active["on"] = True
                self.on_lighting("frame_overexposed")
            return CalibrationResult(ok=True, lock=_synth())

    def current_frame(exp=None):
        if not spike_active["on"]:
            return grid_ok
        if recovers and exp is not None and exp <= 50:
            return grid_ok
        return overexposed

    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: current_frame(None),
        manual_frame_fn=lambda exp: current_frame(exp),
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=MidFlashCalibrator,
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    try:
        service.start(trigger="manual", empty_confirmed=True)
        if recovers:
            assert service.wait(timeout=5) is True
            assert service.status()["phase"] == "ready"
            assert capture.current_exposure == 50.0
        else:
            deadline = time.monotonic() + 3.0
            while service.status()["phase"] != "lighting_paused" and time.monotonic() < deadline:
                time.sleep(0.01)
            assert service.status()["phase"] == "lighting_paused"
            assert service.status()["pause_reason"] == "frame_overexposed"
            # Attempted suppression only once (5 ladder steps)
            exp_writes = [exp for exp, _ in capture.control_calls if exp is not None]
            assert len(exp_writes) == 5
    finally:
        service.stop()


@pytest.mark.parametrize("initial_overexposed", [True, False])
def test_wait_lighting_auto_suppress_does_not_skip_pause_when_grid_hidden(tmp_path, initial_overexposed):
    # Uniform frames with no grid (grid_visible == False), either initially 254 (suppresses to 150)
    # or already 150 (needs_suppression=False). In both cases verify has grid_visible == False,
    # so _wait_lighting MUST NOT return early and MUST preserve pause_reason == "frame_overexposed".
    uniform_150 = np.full((360, 640, 3), 150, np.uint8)
    uniform_254 = np.full((360, 640, 3), 254, np.uint8)

    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: uniform_254 if initial_overexposed else uniform_150,
        manual_frame_fn=lambda exp: (
            uniform_150 if (not initial_overexposed or (exp is not None and exp <= 50)) else uniform_254
        ),
    )
    service = GeometryCalibrationService(led=FakeLed(), capture=capture, save_path=tmp_path / "g.npz")
    gate = CalibrationStabilityGate()
    errors = []

    def run_wait():
        try:
            service._wait_lighting("frame_overexposed", gate, allow_auto_suppress=True)
        except CalibrationCancelled:
            pass
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=run_wait, daemon=True)
    thread.start()
    deadline = time.monotonic() + 3.0
    while service.status()["phase"] != "lighting_paused" and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)

    assert not errors
    assert thread.is_alive(), "wait_lighting returned early even though grid_visible is False"
    status = service.status()
    assert status["phase"] == "lighting_paused", status
    assert status["pause_reason"] == "frame_overexposed"
    service.cancel()
    thread.join(timeout=2)
    service.stop()


def test_suppression_respects_cancel_event(tmp_path):
    service_ref = {}

    def cancel_on_step1(exposure, _auto):
        if exposure == 100.0:
            service_ref["svc"].cancel()

    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: np.full((64, 64, 3), 254, np.uint8),
        manual_frame_fn=lambda _exp: np.full((64, 64, 3), 254, np.uint8),
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_ON,
        on_control=cancel_on_step1,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
    )
    service_ref["svc"] = service
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "cancelled"
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
    assert capture.controls_effective is True
    assert not (tmp_path / "geometry.npz").exists()
    service.stop()


@pytest.mark.parametrize("scope", ["whole", "board"])
def test_wait_stable_suppression_no_frames_fails_without_lighting_pause(tmp_path, scope):
    class LiveCalibrator:
        def __init__(self, **_kwargs):
            pass

        def configure_live(self, **_kwargs):
            pass

        def calibrate(self):
            raise AssertionError("must fail with no_frames before calibrate()")

    ok_150 = np.full((360, 640, 3), 150, np.uint8)
    over_254 = np.full((360, 640, 3), 254, np.uint8)
    glare = _render_grid_frame(125, 242, 205, glare_patch=True)
    ae_calls = [0]

    def ae_frame():
        ae_calls[0] += 1
        if scope == "whole":
            return ok_150 if ae_calls[0] <= 2 else over_254
        return glare

    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=ae_frame,
        manual_frame_fn=lambda _exp: None,
    )
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=LiveCalibrator,
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0

    try:
        service.start(trigger="manual", empty_confirmed=True)
        deadline = time.monotonic() + 3.0
        while service.status()["phase"] not in ("failed", "lighting_paused") and time.monotonic() < deadline:
            time.sleep(0.01)
        if service.status()["phase"] == "failed":
            assert service.wait(timeout=2) is True
        status = service.status()
        assert status["phase"] == "failed", status
        assert status["error"] == "no_frames"
    finally:
        service.stop()


def test_commit_with_suppressed_exposure_hands_off_before_clear_and_skips_hw_ae(tmp_path):
    """Commit after exposure suppression hands off 50.0 before clearing and skips HW AE."""
    ok_150 = np.full((64, 64, 3), 150, np.uint8)
    over_254 = np.full((64, 64, 3), 254, np.uint8)
    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: over_254,
        manual_frame_fn=lambda exp: ok_150 if exp <= 50.0 else over_254,
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_ON,
    )
    handed_off: list[float] = []
    resumed: list[bool] = []
    led = FakeLed()

    service = GeometryCalibrationService(
        led=led,
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
        restore_auto_exposure_on_success=True,
        on_exposure_handoff=lambda exp: handed_off.append(exp),
        on_resume=lambda: resumed.append(True),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0
    service.EXPOSURE_SUPPRESS_SETTLE_MS = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert handed_off == [50.0]
    assert service._suppressed_exposure is None
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
    assert capture.control_calls[-1] == (50.0, CAMERA_AUTO_EXPOSURE_MANUAL)
    assert led.clear_calls >= 1
    assert resumed == [True]
    service.stop()


def test_handoff_exception_falls_back_to_hw_ae_and_still_clears_led_and_resumes(tmp_path, caplog):
    """An exception in on_exposure_handoff is logged, falls back to HW AE, clears LED, and resumes."""
    ok_150 = np.full((64, 64, 3), 150, np.uint8)
    over_254 = np.full((64, 64, 3), 254, np.uint8)
    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: over_254,
        manual_frame_fn=lambda exp: ok_150 if exp <= 50.0 else over_254,
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_ON,
    )
    led = FakeLed()
    resumed: list[bool] = []

    def boom(_exp: float) -> None:
        raise RuntimeError("vision worker unavailable")

    service = GeometryCalibrationService(
        led=led,
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
        restore_auto_exposure_on_success=True,
        on_exposure_handoff=boom,
        on_resume=lambda: resumed.append(True),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0
    service.EXPOSURE_SUPPRESS_SETTLE_MS = 0.0

    with caplog.at_level(logging.WARNING):
        service.start(trigger="manual", empty_confirmed=True)
        assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert service._suppressed_exposure is None
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_ON)
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
    assert led.clear_calls >= 1
    assert resumed == [True]
    assert "vision worker unavailable" in caplog.text
    service.stop()


def test_commit_without_suppressed_exposure_still_restores_hw_ae(tmp_path):
    """Normal commit without suppression does not call on_exposure_handoff and restores HW AE."""
    capture = RestoringFakeCapture(current_auto_exposure=CAMERA_AUTO_EXPOSURE_ON, current_exposure=140.0)
    handed_off: list[float] = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
        restore_auto_exposure_on_success=True,
        on_exposure_handoff=lambda exp: handed_off.append(exp),
    )

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert handed_off == []
    assert capture.control_calls[-1] == (None, CAMERA_AUTO_EXPOSURE_ON)
    assert capture.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
    service.stop()


def test_auto_exposure_off_skips_handoff_callback(tmp_path):
    """When restore_auto_exposure_on_success=False (auto_exposure='off'), handoff is never called."""
    ok_150 = np.full((64, 64, 3), 150, np.uint8)
    over_254 = np.full((64, 64, 3), 254, np.uint8)
    capture = _SuppressibleOverexposureCapture(
        ae_frame_fn=lambda: over_254,
        manual_frame_fn=lambda exp: ok_150 if exp <= 50.0 else over_254,
        current_auto_exposure=CAMERA_AUTO_EXPOSURE_ON,
    )
    handed_off: list[float] = []
    service = GeometryCalibrationService(
        led=FakeLed(),
        capture=capture,
        save_path=tmp_path / "geometry.npz",
        calibrator_factory=_result_calibrator_factory(CalibrationResult(ok=True, lock=_synth())),
        restore_auto_exposure_on_success=False,
        on_exposure_handoff=lambda exp: handed_off.append(exp),
    )
    service.EXPOSURE_CONVERGE_POLL_S = 0.0
    service.EXPOSURE_SUPPRESS_SETTLE_MS = 0.0

    service.start(trigger="manual", empty_confirmed=True)
    assert service.wait(timeout=5) is True

    assert service.status()["phase"] == "ready"
    assert handed_off == []
    assert capture.control_calls[-1] == (50.0, CAMERA_AUTO_EXPOSURE_MANUAL)
    service.stop()
