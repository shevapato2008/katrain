import numpy as np
import pytest

from katrain.vision.auto_exposure import BrightnessStats, meter_brightness


def board_image(level, size=200, margin_frac=0.05):
    img = np.full((size, size, 3), level, dtype=np.uint8)
    return img


class TestMeterBrightness:
    def test_uniform_levels(self):
        assert meter_brightness(board_image(140)).median == pytest.approx(140, abs=2)
        assert meter_brightness(board_image(40)).median == pytest.approx(40, abs=2)

    def test_median_ignores_small_glare_spot(self):
        img = board_image(140)
        img[80:100, 80:100] = 255  # small blown patch
        stats = meter_brightness(img)
        assert stats.median == pytest.approx(140, abs=2)  # median unmoved
        assert stats.clip_frac > 0.005  # but the clip guard sees it

    def test_margin_is_excluded(self):
        # bright margin ring around a dark grid region must not lift the reading
        img = np.full((200, 200, 3), 250, dtype=np.uint8)
        pad = int(round(200 * 1.0 / 20))
        img[pad : 200 - pad, pad : 200 - pad] = 60
        stats = meter_brightness(img, margin_cells=1.0)
        assert stats.median == pytest.approx(60, abs=2)

    def test_grayscale_input_supported(self):
        img = np.full((200, 200), 100, dtype=np.uint8)
        assert meter_brightness(img).median == pytest.approx(100, abs=2)


class TestCameraRuntimeControls:
    class FakeCapture:
        def __init__(self, auto_exposure=3.0, exposure=100.0, frame_levels=None):
            import cv2

            self.opened = True
            self.values = {
                cv2.CAP_PROP_AUTO_EXPOSURE: auto_exposure,
                cv2.CAP_PROP_EXPOSURE: exposure,
                cv2.CAP_PROP_FRAME_WIDTH: 1280.0,
                cv2.CAP_PROP_FRAME_HEIGHT: 720.0,
                cv2.CAP_PROP_FOURCC: 0.0,
            }
            self.control_writes = []
            self.failed_writes = set()
            self.get_calls = []
            self.readback_overrides = {}
            self.frame_levels = list(frame_levels or [145])
            self.read_calls = 0

        def isOpened(self):
            return self.opened

        def release(self):
            self.opened = False

        def set(self, prop, value):
            import cv2

            if prop in (cv2.CAP_PROP_AUTO_EXPOSURE, cv2.CAP_PROP_EXPOSURE):
                self.control_writes.append((prop, value))
            if (prop, value) in self.failed_writes:
                return False
            self.values[prop] = value
            return True

        def get(self, prop):
            self.get_calls.append(prop)
            if prop in self.readback_overrides:
                return self.readback_overrides[prop]
            return self.values.get(prop, 0.0)

        def read(self):
            index = min(self.read_calls, len(self.frame_levels) - 1)
            level = self.frame_levels[index]
            self.read_calls += 1
            return True, np.full((80, 120, 3), level, dtype=np.uint8)

    @staticmethod
    def open_with_captures(monkeypatch, cam, captures):
        from katrain.vision import camera as camera_module

        queue = iter(captures)
        monkeypatch.setattr(camera_module.cv2, "VideoCapture", lambda _arg: next(queue))
        monkeypatch.setattr(cam, "_reader_loop", lambda: None)

    def test_hbv_camera_uses_native_v4l2_exposure_modes(self):
        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON

        assert CAMERA_AUTO_EXPOSURE_MANUAL == 1.0
        assert CAMERA_AUTO_EXPOSURE_ON == 3.0

    def test_pending_controls_applied_and_verified(self):
        from unittest.mock import MagicMock

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        cam = CameraManager(device_id=0)
        cap = MagicMock()
        cap.set.return_value = True
        cap.get.side_effect = [1.0, 800.0]
        cam._cap = cap
        cam.request_controls(exposure=800.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        assert cam.controls_effective is True

    def test_open_caches_native_control_readbacks(self, monkeypatch):
        from katrain.vision.camera import CameraManager

        cap = self.FakeCapture(auto_exposure=3.0, exposure=432.0)
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [cap])

        assert cam.open() is True
        assert cam.initial_exposure == 432.0
        assert cam.current_auto_exposure == 3.0
        assert cam.current_exposure == 432.0
        get_count = len(cap.get_calls)
        assert cam.current_auto_exposure == 3.0
        assert cam.current_exposure == 432.0
        assert len(cap.get_calls) == get_count
        cam.close()

    def test_open_explicitly_enables_hardware_ae_when_exposure_is_not_locked(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_ON, CameraManager

        # UVC controls survive process restarts on the board.  An uncalibrated
        # machine must therefore actively leave a previous manual mode instead
        # of trusting whatever state the camera happened to retain.
        cap = self.FakeCapture(auto_exposure=1.0, exposure=432.0)
        cam = CameraManager(device_id=0, warmup_seconds=0, lock_exposure=False)
        self.open_with_captures(monkeypatch, cam, [cap])

        assert cam.open() is True
        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON) in cap.control_writes
        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
        assert cam.controls_effective is True
        assert cam._pending_controls == {}
        cam.close()

    @pytest.mark.parametrize("failure", ["write", "readback"])
    def test_open_reports_unverified_hardware_ae(self, monkeypatch, failure):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_ON, CameraManager

        cap = self.FakeCapture(auto_exposure=1.0)
        if failure == "write":
            cap.failed_writes.add((cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON))
        else:
            cap.readback_overrides[cv2.CAP_PROP_AUTO_EXPOSURE] = 1.0
        cam = CameraManager(device_id=0, warmup_seconds=0, lock_exposure=False)
        self.open_with_captures(monkeypatch, cam, [cap])

        assert cam.open() is True
        assert cam.controls_effective is False
        assert cam._pending_controls == {}
        cam.close()

    def test_reopen_reverifies_hardware_ae(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_ON, CameraManager

        first = self.FakeCapture(auto_exposure=1.0)
        reopened = self.FakeCapture(auto_exposure=1.0)
        reopened.failed_writes.add((cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON))
        cam = CameraManager(device_id=0, warmup_seconds=0, lock_exposure=False)
        self.open_with_captures(monkeypatch, cam, [first, reopened])

        assert cam.open() is True
        assert cam.controls_effective is True
        assert cam.open() is True
        assert cam.controls_effective is False
        cam.close()

    def test_open_configuration_does_not_report_a_runtime_control_result(self, monkeypatch):
        from katrain.vision.camera import CameraManager

        cap = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        cam = CameraManager(device_id=0, warmup_seconds=0, lock_exposure=True, exposure=200.0)
        self.open_with_captures(monkeypatch, cam, [cap])

        assert cam.open() is True
        assert cam.controls_effective is None
        cam.close()

    def test_lock_without_fixed_exposure_converges_then_locks_without_writing_exposure(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON, CameraManager

        first = self.FakeCapture(auto_exposure=1.0, exposure=5000.0, frame_levels=[130] * 6)
        reopened = self.FakeCapture(auto_exposure=1.0, exposure=5000.0, frame_levels=[140] * 6)
        cam = CameraManager(device_id=0, warmup_seconds=0, lock_exposure=True, exposure=None)
        self.open_with_captures(monkeypatch, cam, [first, reopened])

        assert cam.open() is True
        assert cam.controls_effective is True
        assert first.control_writes == [
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON),
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL),
        ]
        assert cam._desired_exposure is None

        assert cam.open() is True
        assert cam.controls_effective is True
        assert reopened.control_writes == [
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON),
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL),
        ]
        assert cam._desired_exposure is None
        cam.close()

    def test_lock_without_fixed_exposure_falls_back_to_hardware_auto_when_locked_frames_are_dark(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON, CameraManager

        cap = self.FakeCapture(auto_exposure=1.0, exposure=5000.0, frame_levels=[140, 140, 140, 2, 2, 2, 2, 2, 2])
        cam = CameraManager(device_id=0, warmup_seconds=0, lock_exposure=True, exposure=None)
        self.open_with_captures(monkeypatch, cam, [cap])

        assert cam.open() is True
        assert cam.controls_effective is False
        assert cap.control_writes == [
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON),
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL),
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON),
        ]
        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
        assert cam._desired_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
        assert cam._desired_exposure is None
        cam.close()

    def test_manual_only_runtime_control_never_promotes_exposure_readback_to_replay_target(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON, CameraManager

        first = self.FakeCapture(auto_exposure=CAMERA_AUTO_EXPOSURE_ON, exposure=5000.0, frame_levels=[135] * 20)
        reopened = self.FakeCapture(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL, exposure=5000.0, frame_levels=[135] * 6)
        cam = CameraManager(device_id=0, warmup_seconds=0, lock_exposure=True, exposure=None)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        assert cam._desired_exposure == 600.0
        cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
        cam._apply_pending_controls()
        first.values[cv2.CAP_PROP_EXPOSURE] = 5000.0

        cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()

        assert cam.controls_effective is True
        assert cam._desired_exposure is None
        assert cam.open() is True
        assert (cv2.CAP_PROP_EXPOSURE, 5000.0) not in reopened.control_writes
        assert reopened.control_writes == [
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON),
            (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL),
        ]
        cam.close()

    def test_runtime_control_readbacks_are_cached(self):
        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        cap = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        cam = CameraManager(device_id=0)
        cam._cap = cap

        cam.request_controls(exposure=800.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()

        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
        assert cam.current_exposure == 800.0
        get_count = len(cap.get_calls)
        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
        assert cam.current_exposure == 800.0
        assert len(cap.get_calls) == get_count

    def test_successful_manual_controls_are_replayed_on_reopen(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        reopened = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=800.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()

        assert cam.open() is True

        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL) in reopened.control_writes
        assert (cv2.CAP_PROP_EXPOSURE, 800.0) in reopened.control_writes
        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
        assert cam.current_exposure == 800.0
        cam.close()

    def test_successful_hardware_auto_mode_is_replayed_on_reopen(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_ON, CameraManager

        first = self.FakeCapture(auto_exposure=1.0, exposure=100.0)
        reopened = self.FakeCapture(auto_exposure=1.0, exposure=50.0)
        cam = CameraManager(device_id=0, warmup_seconds=0, lock_exposure=True)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
        cam._apply_pending_controls()

        assert cam.open() is True

        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON) in reopened.control_writes
        assert (cv2.CAP_PROP_AUTO_EXPOSURE, 1.0) not in reopened.control_writes
        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
        cam.close()

    def test_failed_runtime_request_does_not_replace_replay_state(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        reopened = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        first.failed_writes.add((cv2.CAP_PROP_EXPOSURE, 800.0))
        cam.request_controls(exposure=800.0)
        cam._apply_pending_controls()
        assert cam.controls_effective is False

        assert cam.open() is True

        assert (cv2.CAP_PROP_EXPOSURE, 600.0) in reopened.control_writes
        assert (cv2.CAP_PROP_EXPOSURE, 800.0) not in reopened.control_writes
        assert cam.current_exposure == 600.0
        cam.close()

    def test_auto_success_and_exposure_failure_preserve_the_replay_snapshot(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        reopened = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        first.failed_writes.add((cv2.CAP_PROP_EXPOSURE, 800.0))

        cam.request_controls(exposure=800.0, auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
        cam._apply_pending_controls()

        assert cam.controls_effective is False
        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
        assert cam.current_exposure == 600.0
        assert cam.open() is True
        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL) in reopened.control_writes
        assert (cv2.CAP_PROP_EXPOSURE, 600.0) in reopened.control_writes
        cam.close()

    def test_auto_failure_and_exposure_success_preserve_the_replay_snapshot(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        reopened = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        first.failed_writes.add((cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON))

        cam.request_controls(exposure=800.0, auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
        cam._apply_pending_controls()

        assert cam.controls_effective is False
        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
        assert cam.current_exposure == 800.0
        assert cam.open() is True
        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL) in reopened.control_writes
        assert (cv2.CAP_PROP_EXPOSURE, 600.0) in reopened.control_writes
        cam.close()

    def test_manual_only_with_nonfinite_exposure_preserves_the_replay_snapshot(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        reopened = self.FakeCapture(auto_exposure=1.0, exposure=50.0)
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
        cam._apply_pending_controls()
        first.values[cv2.CAP_PROP_EXPOSURE] = float("nan")

        cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()

        assert cam.controls_effective is False
        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
        assert cam.current_exposure is None
        assert cam.open() is True
        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_ON) in reopened.control_writes
        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL) not in reopened.control_writes
        cam.close()

    def test_reopen_verifies_replay_writes_and_readbacks_without_losing_snapshot(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        rejected = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        rejected.failed_writes.add((cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL))
        mismatched = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        mismatched.readback_overrides[cv2.CAP_PROP_AUTO_EXPOSURE] = 3.0
        recovered = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        unavailable = self.FakeCapture()
        unavailable.opened = False
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, rejected, mismatched, recovered, unavailable])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        assert cam.controls_effective is True

        assert cam.open() is True
        assert cam.controls_effective is False
        assert cam.open() is True
        assert cam.controls_effective is False
        assert cam.open() is True
        assert cam.controls_effective is True
        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL) in recovered.control_writes
        assert (cv2.CAP_PROP_EXPOSURE, 600.0) in recovered.control_writes

        assert cam.open() is False
        assert cam.controls_effective is None

    def test_older_batch_cannot_publish_effectiveness_over_a_newer_request(self):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        cap = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        cam = CameraManager(device_id=0)
        cam._cap = cap
        original_set = cap.set
        enqueued_newer_request = False

        def interleaved_set(prop, value):
            nonlocal enqueued_newer_request
            result = original_set(prop, value)
            if prop == cv2.CAP_PROP_AUTO_EXPOSURE and not enqueued_newer_request:
                enqueued_newer_request = True
                cam.request_controls(exposure=700.0)
            return result

        cap.set = interleaved_set
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)

        cam._apply_pending_controls()

        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
        assert cam.current_exposure == 600.0
        assert cam.controls_effective is None

        cam._apply_pending_controls()
        assert cam.current_exposure == 700.0
        assert cam.controls_effective is True

    def test_reopen_does_not_publish_snapshot_result_over_pending_request(self, monkeypatch):
        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        reopened = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        assert cam.controls_effective is True
        cam.request_controls(exposure=700.0)
        assert cam.controls_effective is None

        assert cam.open() is True

        assert cam.current_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
        assert cam.current_exposure == 600.0
        assert cam.controls_effective is None

        cam._apply_pending_controls()
        assert cam.current_exposure == 700.0
        assert cam.controls_effective is True
        cam.close()

    def test_native_manual_readback_tolerance_replays_canonical_mode_and_exposure(self, monkeypatch):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        first.readback_overrides[cv2.CAP_PROP_AUTO_EXPOSURE] = 1.005
        reopened = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        reopened.readback_overrides[cv2.CAP_PROP_AUTO_EXPOSURE] = 1.005
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        assert cam.controls_effective is True

        assert cam.open() is True

        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL) in reopened.control_writes
        assert (cv2.CAP_PROP_EXPOSURE, 600.0) in reopened.control_writes
        assert cam.current_auto_exposure == 1.005
        assert cam.controls_effective is True
        cam.close()

    @pytest.mark.parametrize("invalid_controls", [{"auto_exposure": float("inf")}, {"exposure": float("inf")}])
    def test_nonfinite_target_is_rejected_without_touching_camera_or_snapshot(self, monkeypatch, invalid_controls):
        import cv2

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        first = self.FakeCapture(auto_exposure=3.0, exposure=100.0)
        reopened = self.FakeCapture(auto_exposure=3.0, exposure=50.0)
        cam = CameraManager(device_id=0, warmup_seconds=0)
        self.open_with_captures(monkeypatch, cam, [first, reopened])
        assert cam.open() is True
        cam.request_controls(exposure=600.0, auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        writes_before_invalid_request = list(first.control_writes)

        cam.request_controls(**invalid_controls)
        cam._apply_pending_controls()

        assert cam.controls_effective is False
        assert first.control_writes == writes_before_invalid_request
        assert cam.open() is True
        assert (cv2.CAP_PROP_AUTO_EXPOSURE, CAMERA_AUTO_EXPOSURE_MANUAL) in reopened.control_writes
        assert (cv2.CAP_PROP_EXPOSURE, 600.0) in reopened.control_writes
        cam.close()

    def test_readback_mismatch_marks_ineffective(self):
        from unittest.mock import MagicMock

        from katrain.vision.camera import CameraManager

        cam = CameraManager(device_id=0)
        cap = MagicMock()
        cap.set.return_value = True
        cap.get.return_value = 0.0  # platform ignored the write (macOS behavior)
        cam._cap = cap
        cam.request_controls(exposure=800.0)
        cam._apply_pending_controls()
        assert cam.controls_effective is False

    def test_manual_auto_exposure_readback_is_verified(self):
        from unittest.mock import MagicMock

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        cam = CameraManager(device_id=0)
        cap = MagicMock()
        cap.set.return_value = True
        cap.get.return_value = 3.0  # driver stayed in auto mode
        cam._cap = cap
        cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        assert cam.controls_effective is False

    def test_native_v4l2_manual_readback_is_accepted(self):
        from unittest.mock import MagicMock

        from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CameraManager

        cam = CameraManager(device_id=0)
        cap = MagicMock()
        cap.set.return_value = True
        cap.get.return_value = 1.0  # native V4L2 exposure_auto=1 (manual)
        cam._cap = cap
        cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        cam._apply_pending_controls()
        assert cam.controls_effective is True

    def test_no_pending_is_noop(self):
        from katrain.vision.camera import CameraManager

        cam = CameraManager(device_id=0)
        cam._apply_pending_controls()
        assert cam.controls_effective is None


class TestConfigPlumbing:
    def test_worker_config_carries_ae_fields(self):
        from katrain.vision.config_service import VisionServiceConfig

        wc = VisionServiceConfig().to_worker_config()
        assert wc["auto_exposure"] == "hardware"
        assert "ae_target_lo" not in wc
        assert "ae_target_hi" not in wc
        wc = VisionServiceConfig(auto_exposure="off").to_worker_config()
        assert wc["auto_exposure"] == "off"


def test_software_ae_symbols_removed_and_frame_metadata_8_positional_args():
    import katrain.vision.auto_exposure as ae_mod
    from katrain.vision.camera import CameraManager, FrameMetadata

    assert not hasattr(ae_mod, "ExposureController")
    assert not hasattr(CameraManager, "explicit_exposure")
    meta = FrameMetadata(1, 2, 3.0, 4, 4, True, 2.5, False)
    assert (meta.stream_generation, meta.frame_seq, meta.advisory) == (1, 2, False)
    assert (meta.explicit_exposure, meta.explicit_auto_exposure) == (None, None)
    assert not hasattr(meta, "exposure")
    assert not hasattr(meta, "auto_exposure")
    assert not hasattr(meta, "gain")


def test_meter_brightness_detects_corner_cell_blowout_on_950x950():
    img = np.full((950, 950, 3), 150, dtype=np.uint8)
    py = int(round(950 * 1.0 / (19 - 1 + 2.0)))
    inner_h = 950 - 2 * py
    y0 = py + int(18 * inner_h / 19)
    x0 = py + int(18 * inner_h / 19)
    img[y0 : 950 - py, x0 : 950 - py] = 254

    stats = meter_brightness(img, margin_cells=1.0, grid_size=19)

    assert stats.median == pytest.approx(150.0)
    assert stats.clip_frac < 0.02
    assert stats.max_cell_clip_frac >= 0.90


def test_meter_brightness_handles_small_frames_without_nan():
    for side in (32, 64):
        img = np.full((side, side, 3), 120, dtype=np.uint8)
        img[:, : side // 2] = 254
        stats = meter_brightness(img, margin_cells=1.0, grid_size=19)
        assert np.isfinite(stats.max_cell_clip_frac)
        assert stats.max_cell_clip_frac == pytest.approx(stats.clip_frac)


def test_compute_ambient_proxy_scales_and_guards_none():
    from katrain.vision.auto_exposure import compute_ambient_proxy

    assert compute_ambient_proxy(120.0, None) is None
    assert compute_ambient_proxy(120.0, 0.0) is None
    assert compute_ambient_proxy(120.0, -5.0) is None
    assert compute_ambient_proxy(120.0, float("nan")) is None
    assert compute_ambient_proxy(120.0, float("inf")) is None
    assert compute_ambient_proxy(120.0, float("-inf")) is None
    assert compute_ambient_proxy(float("nan"), 50.0) is None
    assert compute_ambient_proxy(120.0, 50.0) == pytest.approx(120.0 * (166.0 / 50.0))
    assert compute_ambient_proxy(100.0, 50.0, baseline_exposure=100.0) == pytest.approx(200.0)
