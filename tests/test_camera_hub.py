import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
import subprocess
import sys
import uuid

from katrain.web.core.camera_hub import CameraHub, CameraHubConfig


class FakeCamera:
    def __init__(self):
        self.open_calls = 0
        self.close_calls = 0
        self.is_connected = False
        self.frame = np.zeros((4, 6, 3), np.uint8)
        self.fresh_timeouts = []

    def open(self):
        self.open_calls += 1
        self.is_connected = True
        return True

    def close(self):
        self.close_calls += 1
        self.is_connected = False

    def read_frame(self):
        return self.frame.copy()

    def grab_fresh(self, after_ts=None, settle_ms=150.0, timeout=2.0):
        self.fresh_timeouts.append(timeout)
        return self.frame.copy(), 7, 123.0


def test_camera_hub_owns_one_camera_lifecycle():
    camera = FakeCamera()
    hub = CameraHub(CameraHubConfig(device_id=0, width=1920, height=1080), camera=camera)

    hub.start()
    hub.start()
    assert camera.open_calls == 1
    assert hub.is_connected() is True

    frame = hub.read_frame()
    fresh, seq, ts = hub.grab_fresh(after_ts=100.0, settle_ms=10)
    assert frame.shape == (4, 6, 3)
    assert fresh.shape == frame.shape and seq == 7 and ts == 123.0

    hub.stop()
    hub.stop()
    assert camera.close_calls == 1


def test_camera_hub_forwards_exact_metadata_pair_only_through_existing_read_gates():
    from katrain.vision.camera import FrameMetadata

    camera = FakeCamera()
    metadata = FrameMetadata(3, 12, 45.0, 7, 7, True, 44.0, True)
    pair = (camera.frame, metadata)
    calls = []

    def read_metadata():
        calls.append(1)
        return pair

    camera.read_frame_with_metadata = read_metadata
    validated = []

    def validate_metadata(stamp):
        validated.append(stamp)
        return stamp is metadata

    camera.is_frame_metadata_current = validate_metadata
    camera.read_frame = lambda: pytest.fail("metadata forwarding must not read an extra frame")
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    assert hub.read_frame_with_metadata() == (None, None)
    assert hub.is_frame_metadata_current(metadata) is False
    hub._started = True
    camera.is_connected = True
    assert hub.read_frame_with_metadata() is pair
    assert hub.is_frame_metadata_current(metadata) is True
    assert validated == [metadata]
    assert hub.is_frame_metadata_current(None) is False
    assert calls == [1]
    with hub._usb_lock:
        hub._usb_request = object()
    assert hub.read_frame_with_metadata() == (None, None)
    assert hub.is_frame_metadata_current(metadata) is False
    with hub._usb_lock:
        hub._usb_request = None

    owned, release = threading.Event(), threading.Event()

    def hold_lifecycle():
        with hub._lifecycle_lock:
            owned.set()
            assert release.wait(1)

    holder = threading.Thread(target=hold_lifecycle)
    try:
        holder.start()
        assert owned.wait(1)
        assert hub.read_frame_with_metadata() == (None, None)
        assert hub.is_frame_metadata_current(metadata) is False
    finally:
        release.set()
        holder.join(1)
    camera.is_connected = False
    hub.set_usb_startup_check(lambda: False)
    assert hub.read_frame_with_metadata() == (None, None)
    assert hub.is_frame_metadata_current(metadata) is False
    assert calls == [1]
    assert validated == [metadata, None]
    camera.is_connected = True
    del camera.read_frame_with_metadata
    del camera.is_frame_metadata_current
    assert hub.read_frame_with_metadata() == (None, None)
    assert hub.is_frame_metadata_current(metadata) is False


@pytest.mark.parametrize("timeout", [None, 0.5])
def test_grab_fresh_waits_for_preview_and_only_spends_remaining_timeout(timeout):
    preview_entered, preview_release, captured = threading.Event(), threading.Event(), threading.Event()
    requested = threading.Event()

    class PreviewCamera(FakeCamera):
        def read_frame(self):
            preview_entered.set()
            assert preview_release.wait(2)
            return super().read_frame()

    camera = PreviewCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()
    preview = threading.Thread(target=hub.read_frame)
    results = []
    elapsed = []

    def capture():
        started = time.monotonic()
        requested.set()
        results.append(hub.grab_fresh(after_ts=100.0, settle_ms=10, timeout=timeout))
        elapsed.append(time.monotonic() - started)
        captured.set()

    fresh = threading.Thread(target=capture)
    try:
        preview.start()
        assert preview_entered.wait(1)
        fresh.start()
        assert requested.wait(1)
        assert not captured.wait(0.04), "fresh capture returned while preview still owned the camera"
        preview_release.set()
        assert captured.wait(1)
        assert results[0][1:] == (7, 123.0)
        assert results[0][0].shape == camera.frame.shape
        budget = 2.0 if timeout is None else timeout
        assert 0 < camera.fresh_timeouts[0] <= budget - 0.03
        assert camera.fresh_timeouts[0] == pytest.approx(budget - elapsed[0], abs=0.02)
    finally:
        preview_release.set()
        preview.join(2)
        if fresh.ident is not None:
            fresh.join(2)
        hub.stop()


def test_read_frame_with_metadata_succeeds_while_grab_fresh_waits():
    from katrain.vision.camera import FrameMetadata

    grab_entered, grab_release = threading.Event(), threading.Event()
    meta = FrameMetadata(1, 2, 10.0, 1, 1, True, 9.0, False)

    class BlockingGrabCamera(FakeCamera):
        def read_frame_with_metadata(self):
            return self.frame.copy(), meta

        def grab_fresh(self, after_ts=None, settle_ms=150.0, timeout=2.0):
            grab_entered.set()
            assert grab_release.wait(2)
            return super().grab_fresh(after_ts=after_ts, settle_ms=settle_ms, timeout=timeout)

    camera = BlockingGrabCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()
    fresh_results = []
    fresh = threading.Thread(target=lambda: fresh_results.append(hub.grab_fresh(timeout=1.0)))
    try:
        fresh.start()
        assert grab_entered.wait(1)
        frame = hub.read_frame()
        pair = hub.read_frame_with_metadata()
        assert frame is not None and frame.shape == camera.frame.shape
        assert pair[0] is not None and pair[1] is meta
        assert hub._lifecycle_lock.acquire(blocking=False)
        hub._lifecycle_lock.release()
    finally:
        grab_release.set()
        fresh.join(2)
        hub.stop()
    assert fresh_results and fresh_results[0][1:] == (7, 123.0)


def test_usb_recovery_aborts_inflight_grab_fresh_within_budget(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01, raising=False)
    grab_entered, grab_aborted, close_during_grab = threading.Event(), threading.Event(), threading.Event()

    class AbortableGrabCamera(RecoveringCamera):
        def abort_grab_fresh(self):
            grab_aborted.set()

        def grab_fresh(self, after_ts=None, settle_ms=150.0, timeout=2.0):
            grab_entered.set()
            assert grab_aborted.wait(timeout)
            return None, 0, 0.0

        def close(self):
            if not grab_aborted.is_set():
                close_during_grab.set()
            super().close()

    camera = AbortableGrabCamera()
    camera.available = True
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()
    fresh_results = []
    fresh = threading.Thread(target=lambda: fresh_results.append(hub.grab_fresh(timeout=2.0)))
    try:
        fresh.start()
        assert grab_entered.wait(1)
        started = time.monotonic()
        assert hub.begin_usb_recovery(timeout=0.5) is True
        elapsed = time.monotonic() - started
        assert elapsed < 0.3
        assert grab_aborted.is_set()
        assert not close_during_grab.is_set()
        fresh.join(1)
        assert not fresh.is_alive()
        assert fresh_results == [(None, 0, 0.0)]
    finally:
        grab_aborted.set()
        fresh.join(1)
        hub.stop()


def test_grab_fresh_times_out_waiting_for_lifecycle_lock():
    camera = FakeCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()
    try:
        with hub._lifecycle_lock:
            started = time.monotonic()
            result = hub.grab_fresh(timeout=0.04)
            elapsed = time.monotonic() - started
        assert result == (None, 0, 0.0)
        assert 0.03 <= elapsed < 0.3
        assert camera.fresh_timeouts == []
    finally:
        hub.stop()


def test_grab_fresh_does_not_call_camera_after_budget_is_exhausted(monkeypatch):
    from katrain.web.core import camera_hub

    camera = FakeCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()
    clock = iter([10.0, 10.1])
    monkeypatch.setattr(camera_hub, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    try:
        frame, seq, ts = hub.grab_fresh(timeout=0.05)
        assert frame is None
        assert (seq, ts) == (0, 0.0)
        assert camera.fresh_timeouts == []
        assert hub._lifecycle_lock.acquire(blocking=False), "exhausted capture retained lifecycle lock"
        hub._lifecycle_lock.release()
    finally:
        hub.stop()


def test_grab_fresh_waiting_for_stop_does_not_read_closed_camera():
    close_entered, close_release, captured = threading.Event(), threading.Event(), threading.Event()

    class ClosingCamera(FakeCamera):
        def close(self):
            close_entered.set()
            assert close_release.wait(2)
            super().close()

    camera = ClosingCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()
    closer = threading.Thread(target=hub.stop)
    results = []

    def capture():
        results.append(hub.grab_fresh(timeout=0.5))
        captured.set()

    fresh = threading.Thread(target=capture)
    try:
        closer.start()
        assert close_entered.wait(1)
        fresh.start()
        assert not captured.wait(0.03), "capture bypassed the active lifecycle operation"
        close_release.set()
        assert captured.wait(1)
        assert results == [(None, 0, 0.0)]
        assert camera.fresh_timeouts == []
    finally:
        close_release.set()
        closer.join(2)
        if fresh.ident is not None:
            fresh.join(2)
        hub.stop()


def test_preview_reads_stay_nonblocking_while_lifecycle_lock_is_held():
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=FakeCamera())
    hub.start()
    try:
        with hub._lifecycle_lock:
            started = time.monotonic()
            assert hub.read_frame() is None
            assert hub.read_frame_identified() == (None, 0, 0.0)
            assert time.monotonic() - started < 0.1
    finally:
        hub.stop()


class RecoveringCamera(FakeCamera):
    def __init__(self):
        super().__init__()
        self.available = False
        self.recovered = threading.Event()

    def open(self):
        self.open_calls += 1
        self.is_connected = self.available
        if self.is_connected:
            self.recovered.set()
        return self.is_connected

    def read_frame(self):
        if not self.is_connected and not self.open():
            return None
        return super().read_frame()


def test_camera_hub_default_start_still_rejects_missing_camera():
    camera = RecoveringCamera()
    hub = CameraHub(CameraHubConfig(), camera=camera)
    with pytest.raises(RuntimeError, match="Failed to open camera"):
        hub.start()
    assert not hub.is_started
    assert not hub.is_connected()


def test_camera_hub_recovers_initial_absence_and_idle_dropout_without_consumers(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01, raising=False)
    camera = RecoveringCamera()
    hub = CameraHub(CameraHubConfig(), camera=camera)
    try:
        hub.start(allow_unavailable=True)
        hub.start(allow_unavailable=True)
        assert hub.is_started and not hub.is_connected()
        camera.available = True
        assert camera.recovered.wait(1), "camera did not recover without frame consumers"
        assert hub.is_connected()

        camera.recovered.clear()
        camera.is_connected = False  # Reader observed USB disconnection.
        assert camera.recovered.wait(1), "idle camera did not reconnect"
        assert hub.is_connected()
    finally:
        hub.stop()
    attempts = camera.open_calls
    assert not hub.is_connected()
    assert hub.read_frame() is None
    assert hub.grab_fresh() == (None, 0, 0.0)
    assert camera.open_calls == attempts
    assert camera.close_calls == 1


def test_camera_hub_stop_waits_for_recovery_and_closes_its_result(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01, raising=False)
    entered, finish, stopped = threading.Event(), threading.Event(), threading.Event()

    class SlowRecoveryCamera(RecoveringCamera):
        def read_frame(self):
            entered.set()
            assert finish.wait(2)
            return super().read_frame()

    camera = SlowRecoveryCamera()
    hub = CameraHub(CameraHubConfig(), camera=camera)
    hub.start(allow_unavailable=True)
    camera.available = True
    assert entered.wait(1)

    def stop():
        hub.stop()
        stopped.set()

    closer = threading.Thread(target=stop)
    closer.start()
    try:
        assert not stopped.wait(0.03)
        finish.set()
        assert stopped.wait(1)
        assert not hub.is_connected()
        assert not camera.is_connected
    finally:
        finish.set()
        closer.join(2)
        hub.stop()


def test_camera_hub_grab_burst_uses_shared_frame_source():
    camera = FakeCamera()
    hub = CameraHub(CameraHubConfig(), camera=camera)
    hub.start()

    frames = hub.grab_burst(n=3, interval=0)

    assert len(frames) == 3
    assert all(frame.shape == (4, 6, 3) for frame in frames)
    hub.stop()


class ControlCamera(FakeCamera):
    def __init__(self):
        super().__init__()
        self.control_calls = []
        self.controls_effective = True
        self.initial_exposure = 166.0
        self.current_auto_exposure = 1.0
        self.current_exposure = 120.0

    def request_controls(self, exposure=None, auto_exposure=None):
        self.control_calls.append((exposure, auto_exposure))


def test_camera_hub_forwards_runtime_controls_to_the_camera():
    camera = ControlCamera()
    hub = CameraHub(CameraHubConfig(device_id=0), camera=camera)
    hub.start()

    hub.request_controls(exposure=120.0, auto_exposure=0.25)

    assert camera.control_calls == [(120.0, 0.25)]
    assert hub.controls_effective is True
    assert hub.initial_exposure == 166.0
    assert hub.current_auto_exposure == 1.0
    assert hub.current_exposure == 120.0
    hub.stop()


def test_camera_hub_controls_are_inert_before_start():
    hub = CameraHub(CameraHubConfig(device_id=0), camera=None)

    hub.request_controls(exposure=120.0)

    assert hub.controls_effective is None
    assert hub.initial_exposure is None
    assert hub.current_auto_exposure is None
    assert hub.current_exposure is None


def test_same_camera_device_is_busy_until_owner_stops():
    device = f"camera-{uuid.uuid4().hex}"
    first_camera, second_camera = FakeCamera(), FakeCamera()
    first = CameraHub(CameraHubConfig(device_id=device), camera=first_camera)
    second = CameraHub(CameraHubConfig(device_id=device), camera=second_camera)
    first.start()
    try:
        with pytest.raises(RuntimeError, match="[Bb]usy|occupied"):
            second.start()
        assert second_camera.open_calls == 0
    finally:
        first.stop()
    second.start()
    try:
        assert second_camera.open_calls == 1
    finally:
        second.stop()


def test_different_camera_devices_do_not_block_each_other():
    device = uuid.uuid4().hex
    first = CameraHub(CameraHubConfig(device_id=f"{device}-1"), camera=FakeCamera())
    second = CameraHub(CameraHubConfig(device_id=f"{device}-2"), camera=FakeCamera())
    first.start()
    try:
        second.start()
        assert second.is_started
    finally:
        second.stop()
        first.stop()


def test_camera_open_failure_releases_device_for_retry():
    device = f"camera-{uuid.uuid4().hex}"
    broken = FakeCamera()
    broken.open = lambda: False
    first = CameraHub(CameraHubConfig(device_id=device), camera=broken)
    with pytest.raises(RuntimeError, match="Failed to open camera"):
        first.start()
    second = CameraHub(CameraHubConfig(device_id=device), camera=FakeCamera())
    second.start()
    second.stop()


def test_camera_open_exception_releases_device_for_retry():
    device = f"camera-{uuid.uuid4().hex}"
    broken = FakeCamera()

    def fail_open():
        raise OSError("camera unplugged")

    broken.open = fail_open
    first = CameraHub(CameraHubConfig(device_id=device), camera=broken)
    with pytest.raises(OSError, match="camera unplugged"):
        first.start()
    second = CameraHub(CameraHubConfig(device_id=device), camera=FakeCamera())
    second.start()
    second.stop()


def test_partial_camera_open_is_closed_before_lease_is_released():
    device = f"camera-{uuid.uuid4().hex}"
    broken = FakeCamera()
    peer = CameraHub(CameraHubConfig(device_id=device), camera=FakeCamera())
    original_close = broken.close

    def fail_after_open():
        broken.is_connected = True
        raise OSError("failed after opening")

    def close_while_owned():
        with pytest.raises(RuntimeError, match="[Bb]usy|occupied"):
            peer.start()
        original_close()

    broken.open = fail_after_open
    broken.close = close_while_owned
    first = CameraHub(CameraHubConfig(device_id=device), camera=broken)
    with pytest.raises(OSError, match="failed after opening"):
        first.start()
    assert broken.close_calls == 1
    assert broken.is_connected is False
    peer.start()
    peer.stop()


def test_real_camera_manager_thread_start_failure_releases_capture_before_lease(monkeypatch):
    from katrain.vision import camera as camera_module

    device = f"camera-{uuid.uuid4().hex}"
    peer = CameraHub(CameraHubConfig(device_id=device), camera=FakeCamera())

    class Capture:
        released = False

        def isOpened(self):
            return not self.released

        def set(self, *_args):
            return True

        def get(self, *_args):
            return 0.0

        def release(self):
            with pytest.raises(RuntimeError, match="[Bb]usy|occupied"):
                peer.start()
            self.released = True

    capture = Capture()
    monkeypatch.setattr(camera_module.cv2, "VideoCapture", lambda _device: capture)
    original_start = camera_module.threading.Thread.start

    def fail_thread_start(_thread):
        if _thread.name == "cam-reader":
            raise RuntimeError("camera reader could not start")
        return original_start(_thread)

    monkeypatch.setattr(camera_module.threading.Thread, "start", fail_thread_start)
    camera = camera_module.CameraManager(device_id=device, warmup_seconds=0)
    hub = CameraHub(CameraHubConfig(device_id=device), camera=camera)
    with pytest.raises(RuntimeError, match="camera reader could not start"):
        hub.start()

    assert capture.released is True
    assert camera._cap is None
    assert camera.is_connected is False
    peer.start()
    peer.stop()


def test_linux_high_camera_index_and_device_path_share_a_lease(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    device = 10000 + int(uuid.uuid4().hex[:6], 16)
    first = CameraHub(CameraHubConfig(device_id=device), camera=FakeCamera())
    peer = CameraHub(CameraHubConfig(device_id=f"/dev/video{device}"), camera=FakeCamera())
    first.start()
    try:
        with pytest.raises(RuntimeError, match="[Bb]usy|occupied"):
            peer.start()
    finally:
        peer.stop()
        first.stop()


def test_camera_device_lease_blocks_another_process():
    device = f"camera-{uuid.uuid4().hex}"
    first = CameraHub(CameraHubConfig(device_id=device), camera=FakeCamera())
    script = """import sys
from katrain.web.core.device_lease import DeviceBusy, DeviceLease
try:
    lease = DeviceLease.acquire('camera', sys.argv[1])
except DeviceBusy:
    sys.exit(0)
else:
    lease.release()
    sys.exit(1)
"""
    first.start()
    try:
        result = subprocess.run([sys.executable, "-c", script, device], capture_output=True, text=True, timeout=5)
        assert result.returncode == 0, result.stderr
    finally:
        first.stop()


def test_blocked_reader_retains_device_lease_until_it_exits(monkeypatch):
    device = f"camera-{uuid.uuid4().hex}"
    finish, released = threading.Event(), threading.Event()
    camera = FakeCamera()
    camera._reader_thread = threading.Thread(target=finish.wait, daemon=True)
    camera._reader_thread.start()
    owner = CameraHub(CameraHubConfig(device_id=device), camera=camera)
    peer = CameraHub(CameraHubConfig(device_id=device), camera=FakeCamera())
    owner.start()
    lease = owner._device_lease
    original_release = lease.release

    def release():
        original_release()
        released.set()

    monkeypatch.setattr(lease, "release", release)
    try:
        owner.stop()
        with pytest.raises(RuntimeError, match="[Bb]usy|occupied"):
            peer.start()
        finish.set()
        assert released.wait(1)
        peer.start()
    finally:
        finish.set()
        camera._reader_thread.join(1)
        peer.stop()
        owner.stop()


def test_identified_frame_reads_do_not_reopen_a_stopped_hub():
    class IdentifiedCamera(FakeCamera):
        identified_reads = 0

        def read_frame_identified(self):
            self.identified_reads += 1
            return self.frame.copy(), 7, 3.0

    camera = IdentifiedCamera()
    hub = CameraHub(CameraHubConfig(device_id=f"camera-{uuid.uuid4().hex}"), camera=camera)
    hub.start()
    assert hub.read_frame_identified()[1:] == (7, 3.0)
    hub.stop()
    assert hub.read_frame_identified() == (None, 0, 0.0)
    assert camera.identified_reads == 1


class HotplugMonitor:
    instances = []
    available = True

    def __init__(self, path, callback):
        self.path, self.callback = path, callback
        self.started = False
        self.stopped = False
        self.instances.append(self)

    def start(self):
        self.started = True
        return self.available

    def stop(self):
        self.stopped = True


class HotplugCamera(RecoveringCamera):
    def __init__(self):
        super().__init__()
        self.events = []
        self.event_threads = []

    def handle_device_event(self, action):
        self.events.append(action)
        self.event_threads.append(threading.current_thread().name)
        if action == "remove":
            self.is_connected = False


@pytest.fixture
def hotplug_monitor(monkeypatch):
    from katrain.web.core import camera_hub

    HotplugMonitor.instances = []
    HotplugMonitor.available = True
    monkeypatch.setattr(camera_hub, "UdevDeviceMonitor", HotplugMonitor, raising=False)
    return HotplugMonitor


def test_hub_subscribes_before_initial_open_and_arrival_wakes_owner_within_500ms(hotplug_monitor):
    camera = HotplugCamera()
    original_open = camera.open

    def open_camera():
        assert hotplug_monitor.instances[0].started, "initial reconcile ran before subscribing"
        return original_open()

    camera.open = open_camera
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    try:
        hub.start(allow_unavailable=True)
        camera.available = True
        monitor = hotplug_monitor.instances[0]
        started = time.monotonic()
        monitor.callback("add")
        assert camera.recovered.wait(0.5)
        assert time.monotonic() - started < 0.5
        assert camera.events == ["add"]
        assert camera.event_threads == ["camera-recovery"]
    finally:
        hub.stop()
    assert monitor.stopped


def test_hub_coalesces_events_received_during_start_and_drops_late_events(hotplug_monitor):
    camera = HotplugCamera()
    original_open = camera.open

    def open_camera():
        monitor = hotplug_monitor.instances[0]
        if camera.open_calls == 0:
            monitor.callback("remove")
            monitor.callback("add")
            monitor.callback("add")
        camera.available = True
        return original_open()

    camera.open = open_camera
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start(allow_unavailable=True)
    try:
        deadline = time.monotonic() + 1
        while len(camera.events) < 2 and time.monotonic() < deadline:
            time.sleep(0.005)
        assert camera.events == ["remove", "add"]
    finally:
        hub.stop()
    attempts = camera.open_calls
    hotplug_monitor.instances[0].callback("add")
    assert camera.events == ["remove", "add"]
    assert camera.open_calls == attempts


@pytest.mark.parametrize("monitor_available", [False, True])
def test_monitor_failure_and_lost_events_retain_timer_recovery(monkeypatch, hotplug_monitor, monitor_available):
    hotplug_monitor.available = monitor_available
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01)
    camera = HotplugCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    try:
        hub.start(allow_unavailable=True)
        camera.available = True
        assert camera.recovered.wait(1)
        assert camera.events == []
        assert len(hotplug_monitor.instances) == 1
    finally:
        hub.stop()


def test_stop_queued_event_does_not_reopen_closed_camera(hotplug_monitor):
    camera = HotplugCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start(allow_unavailable=True)
    with hub._lifecycle_lock:
        monitor = hotplug_monitor.instances[0]
        monitor.callback("add")
        # Withdraw pending recovery as shutdown does, before releasing lifecycle ownership.
        hub._recovery_stop.set()
    hub.stop()
    assert camera.open_calls == 1
    assert camera.events == []
    assert monitor.stopped


def test_idle_timer_reconciles_identity_even_while_cached_camera_is_ready(monkeypatch, hotplug_monitor):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01)
    checked = threading.Event()
    camera = HotplugCamera()
    camera.available = True

    def reconcile_device():
        checked.set()
        camera.is_connected = False
        camera.available = False

    camera.reconcile_device = reconcile_device
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    try:
        hub.start()
        assert hub.is_connected()
        assert checked.wait(1)
        assert not hub.is_connected()
    finally:
        hub.stop()


def test_usb_recovery_hides_frames_retains_lease_and_resumes_normal_reader(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01)
    camera = RecoveringCamera()
    camera.available = True
    device = uuid.uuid4().hex
    hub = CameraHub(CameraHubConfig(device_id=device), camera=camera)
    peer = CameraHub(CameraHubConfig(device_id=device), camera=FakeCamera())
    hub.start()
    try:
        assert hub.begin_usb_recovery(timeout=0.5)
        assert not hub.is_connected()
        assert hub.read_frame() is None
        assert hub.read_frame_identified() == (None, 0, 0.0)
        assert hub.grab_fresh(timeout=0.01) == (None, 0, 0.0)
        calls = camera.open_calls
        time.sleep(0.03)
        assert camera.open_calls == calls
        with pytest.raises(RuntimeError, match="[Bb]usy|occupied"):
            peer.start()
        camera.recovered.clear()
        hub.end_usb_recovery()
        hub.end_usb_recovery()
        assert camera.recovered.wait(0.5)
        assert hub.is_connected()
    finally:
        peer.stop()
        hub.stop()
        hub.stop()


def test_usb_recovery_cannot_ack_a_blocked_reader_or_leave_a_late_pause(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01)
    entered, finish = threading.Event(), threading.Event()
    camera = RecoveringCamera()
    camera.available = True
    original_close = camera.close

    def close():
        entered.set()
        assert finish.wait(1)
        original_close()

    camera.close = close
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()
    try:
        started = time.monotonic()
        assert not hub.begin_usb_recovery(timeout=0.03)
        assert time.monotonic() - started < 0.2
        assert entered.is_set()
        camera.recovered.clear()
        finish.set()
        assert camera.recovered.wait(0.5), "timed out pause was applied after its caller left"
        assert hub.is_connected()
    finally:
        finish.set()
        hub.stop()


def test_usb_recovery_requires_old_reader_to_really_exit(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01)
    finish = threading.Event()
    camera = FakeCamera()
    camera._reader_thread = threading.Thread(target=finish.wait, daemon=True)
    camera._reader_thread.start()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()
    try:
        assert not hub.begin_usb_recovery(timeout=0.03)
    finally:
        finish.set()
        camera._reader_thread.join(1)
        hub.stop()


def test_startup_check_precedes_initial_open_and_reconnect(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01)
    allowed = threading.Event()
    camera = RecoveringCamera()
    camera.available = True
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.set_usb_startup_check(allowed.is_set)
    try:
        hub.start(allow_unavailable=True)
        time.sleep(0.03)
        assert camera.open_calls == 0
        assert hub.read_frame() is None
        assert hub.grab_fresh(timeout=0.01) == (None, 0, 0.0)
        allowed.set()
        assert camera.recovered.wait(0.5)
        allowed.clear()
        camera.is_connected = False
        calls = camera.open_calls
        hub.read_frame()
        time.sleep(0.03)
        assert camera.open_calls == calls
    finally:
        hub.stop()


def test_device_recovery_ticks_healthy_camera_outside_lifecycle_lock_and_stops_first(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01)
    ticked = threading.Event()
    camera = FakeCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)

    class Recovery:
        def tick(self):
            assert hub._lifecycle_lock.acquire(blocking=False)
            hub._lifecycle_lock.release()
            ticked.set()

        def stop(self, timeout=2.0):
            assert camera.close_calls == 0
            assert hub._lifecycle_lock.acquire(blocking=False)
            hub._lifecycle_lock.release()
            return True

    hub.set_device_recovery(Recovery())
    hub.start()
    assert ticked.wait(0.5)
    hub.stop()


def test_recovery_tick_can_pause_its_own_camera_and_keeps_ticking_while_paused(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 0.01)
    finished = threading.Event()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=FakeCamera())

    class Recovery:
        calls = 0

        def tick(self):
            self.calls += 1
            if self.calls == 1:
                assert hub.begin_usb_recovery(timeout=0.1)
            else:
                hub.end_usb_recovery()
                finished.set()

        def stop(self, timeout=2.0):
            return True

    hub.set_device_recovery(Recovery())
    try:
        hub.start()
        assert finished.wait(0.5)
    finally:
        hub.stop()


def test_same_thread_pause_spends_timeout_waiting_for_lifecycle_without_late_close(monkeypatch):
    monkeypatch.setattr(CameraHub, "RECOVERY_INTERVAL_S", 10)
    owned, release, done = threading.Event(), threading.Event(), threading.Event()
    camera = FakeCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    hub.start()

    def hold_lifecycle():
        with hub._lifecycle_lock:
            owned.set()
            release.wait(1)

    holder = threading.Thread(target=hold_lifecycle)
    results = []

    def pause_as_owner():
        hub._recovery_thread = threading.current_thread()
        results.append(hub.begin_usb_recovery(timeout=0.03))
        done.set()

    pauser = threading.Thread(target=pause_as_owner)
    worker = hub._recovery_thread
    try:
        holder.start()
        assert owned.wait(0.5)
        pauser.start()
        assert done.wait(0.2), "same-thread pause ignored its lifecycle wait budget"
        assert results == [False]
        assert camera.close_calls == 0
    finally:
        release.set()
        holder.join(1)
        pauser.join(1)
        hub._recovery_thread = worker
        hub.stop()


def test_healthy_cached_frames_do_not_repeat_startup_operation_lock_check():
    checked = []
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=FakeCamera())
    hub.set_usb_startup_check(lambda: checked.append(True) or True)
    try:
        hub.start()
        assert len(checked) == 1
        hub.read_frame()
        hub.grab_fresh(timeout=0.1)
        assert len(checked) == 1
    finally:
        hub.stop()


def test_owner_loop_kills_usb_reset_at_eight_seconds_without_waiting_full_poll(tmp_path):
    from katrain.vision.hardware_recovery_gate import HardwareRecoveryGate
    from katrain.web.core.linux_usb_hub import HubSnapshot, PortSnapshot
    from katrain.web.core.usb_hub_recovery import UsbHubRecovery

    clock = SimpleNamespace(now=1000.0)
    stop = threading.Event()
    waits, launched, killed = [], [], []

    class AdvancingWake:
        def wait(self, delay):
            waits.append(delay)
            clock.now += delay
            return False

        def set(self):
            pass

        def clear(self):
            pass

    class Operation:
        returncode = None

        def poll(self):
            return self.returncode

        def kill(self):
            killed.append(clock.now)
            self.returncode = -9
            stop.set()

        def wait(self, timeout=None):
            return self.returncode

    ports = {
        i: PortSnapshot(
            i,
            i in (3, 4),
            True,
            i == 3,
            False,
            False,
            ("303a", "1001") if i == 3 else None,
            "1-1.3" if i == 3 else None,
        )
        for i in range(1, 5)
    }

    def start_reset(_lock, _candidates):
        launched.append(clock.now)
        return Operation()

    adapter = SimpleNamespace(
        snapshot=lambda: HubSnapshot(True, "1-1", ("1a40", "0101"), ports), start_reset=start_reset
    )
    quiet = SimpleNamespace(begin_usb_recovery=lambda timeout=2: True, end_usb_recovery=lambda: None)
    camera = FakeCamera()
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
    recovery = UsbHubRecovery(
        adapter,
        hub,
        quiet,
        quiet,
        HardwareRecoveryGate(),
        tmp_path / "state" / "state.json",
        clock=lambda: clock.now,
        wall_clock=lambda: clock.now,
    )
    hub.set_device_recovery(recovery)
    hub._started = True
    camera.is_connected = True
    hub._recovery_wake = AdvancingWake()
    worker = threading.Thread(target=hub._recover_loop, args=(stop,), name="camera-recovery")
    hub._recovery_thread = worker
    try:
        worker.start()
        worker.join(1)
        assert not worker.is_alive()
        assert len(launched) == len(killed) == 1
        assert killed[0] - launched[0] == pytest.approx(8.0)
        assert waits == [5.0, 5.0, 5.0, 5.0, 3.0]
    finally:
        stop.set()
        worker.join(1)
        hub.stop()


def test_ack_usb_recovery_drain_timeout_clears_grab_abort_for_future_grabs():
    import numpy as np
    from katrain.vision.camera import CameraManager

    cam = CameraManager(device_id=0)
    cam._connected = True
    cam._stop_event.clear()
    cam._grab_abort.clear()

    # Keep a synthetic active grab so _drain_active_grabs_locked times out without closing cam
    hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=cam)
    hub._started = True
    hub._active_grabs = 1
    req = {"event": threading.Event(), "deadline": time.monotonic() + 0.02, "acked": False}
    hub._usb_request = req
    hub._ack_usb_recovery(req)
    assert req["acked"] is False
    assert not cam._grab_abort.is_set()

    # Also simulate subsequent grab_fresh seeing live connected frame rather than immediate None abort
    with cam._frame_lock:
        cam._latest_frame = np.zeros((4, 4, 3), dtype=np.uint8)
        cam._frame_seq = 7
        cam._frame_ts = time.monotonic() + 1.0
    frame, seq, _ = cam.grab_fresh(after_ts=0.0, settle_ms=0.0, timeout=0.05)
    assert frame is not None and seq == 7


def test_frame_metadata_tracks_confirmed_explicit_exposure_and_replay(monkeypatch):
    import cv2
    from katrain.vision import camera as camera_module
    from katrain.vision.camera import (
        CAMERA_AUTO_EXPOSURE_MANUAL,
        CAMERA_AUTO_EXPOSURE_ON,
        CameraManager,
    )

    class FakeCap:
        def __init__(self, initial_exp=5000.0, initial_ae=CAMERA_AUTO_EXPOSURE_ON):
            self.props = {
                cv2.CAP_PROP_AUTO_EXPOSURE: initial_ae,
                cv2.CAP_PROP_EXPOSURE: initial_exp,
                cv2.CAP_PROP_FRAME_WIDTH: 640.0,
                cv2.CAP_PROP_FRAME_HEIGHT: 480.0,
                cv2.CAP_PROP_FOURCC: 0.0,
            }
            self.reject_writes = False
            self.opened = True

        def isOpened(self):
            return self.opened

        def set(self, prop, value):
            if self.reject_writes and prop in (cv2.CAP_PROP_AUTO_EXPOSURE, cv2.CAP_PROP_EXPOSURE):
                return False
            self.props[prop] = float(value)
            return True

        def get(self, prop):
            return float(self.props.get(prop, 0.0))

        def read(self):
            return True, np.zeros((4, 4, 3), dtype=np.uint8)

        def release(self):
            self.opened = False

    caps = [FakeCap(initial_exp=5000.0), FakeCap(initial_exp=5000.0)]
    cap_iter = iter(caps)
    monkeypatch.setattr(camera_module.cv2, "VideoCapture", lambda _arg: next(cap_iter))

    cam = CameraManager(device_id=0, warmup_seconds=0.0)
    assert cam.open() is True
    try:
        # Shadow readback at open (5000.0) must NEVER populate explicit_exposure.
        deadline = time.monotonic() + 1.0
        meta = None
        while time.monotonic() < deadline:
            _, meta = cam.read_frame_with_metadata()
            if meta is not None:
                break
            time.sleep(0.005)
        assert meta is not None
        assert meta.ownership_known is True
        assert meta.explicit_exposure is None
        assert cam.is_frame_metadata_current(meta) is True
        assert len(cam._controls_snapshot_locked()) == 5

        # Confirmed manual exposure write populates both explicit fields.
        gen = cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL, exposure=50.0)
        assert isinstance(gen, int)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            _, meta = cam.read_frame_with_metadata()
            if meta is not None and meta.controls_applied_generation == gen:
                break
            time.sleep(0.005)
        assert meta is not None and meta.controls_applied_generation == gen
        assert meta.explicit_exposure == 50.0
        assert meta.explicit_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
        assert cam.is_frame_metadata_current(meta) is True

        # Reopen replays desired (MANUAL, 50.0) and populates explicit fields on verified replay.
        assert cam.open() is True
        deadline = time.monotonic() + 1.0
        replayed_meta = None
        while time.monotonic() < deadline:
            _, replayed_meta = cam.read_frame_with_metadata()
            if replayed_meta is not None:
                break
            time.sleep(0.005)
        assert replayed_meta is not None
        assert replayed_meta.explicit_exposure == 50.0
        assert replayed_meta.explicit_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL

        # Manual without exposure clears explicit_exposure.
        gen_man = cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            _, meta = cam.read_frame_with_metadata()
            if meta is not None and meta.controls_applied_generation == gen_man:
                break
            time.sleep(0.005)
        assert meta is not None and meta.controls_applied_generation == gen_man
        assert meta.explicit_exposure is None
        assert meta.explicit_auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL

        # Failed batch clears both explicit fields.
        caps[1].reject_writes = True
        gen_fail = cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL, exposure=20.0)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            _, meta = cam.read_frame_with_metadata()
            if meta is not None and meta.controls_applied_generation == gen_fail:
                break
            time.sleep(0.005)
        assert meta is not None and meta.controls_applied_generation == gen_fail
        assert meta.explicit_exposure is None
        assert meta.explicit_auto_exposure is None

        # Hardware AE clears explicit_exposure and sets explicit_auto_exposure=ON.
        caps[1].reject_writes = False
        gen_auto = cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            _, meta = cam.read_frame_with_metadata()
            if meta is not None and meta.controls_applied_generation == gen_auto:
                break
            time.sleep(0.005)
        assert meta is not None and meta.controls_applied_generation == gen_auto
        assert meta.explicit_exposure is None
        assert meta.explicit_auto_exposure == CAMERA_AUTO_EXPOSURE_ON
    finally:
        cam.close()

    # ownership_known=False must omit explicit exposure fields on FrameMetadata.
    cam2 = CameraManager(device_id=0, warmup_seconds=0.0)
    cam2._explicit_exposure = 50.0
    cam2._explicit_auto_exposure = CAMERA_AUTO_EXPOSURE_MANUAL
    stop = threading.Event()
    reads = [0]

    class RaceCap:
        def read(self):
            reads[0] += 1
            if reads[0] == 1:
                with cam2._controls_lock:
                    cam2._controls_generation += 1
                return True, np.zeros((4, 4, 3), dtype=np.uint8)
            stop.set()
            return True, np.zeros((4, 4, 3), dtype=np.uint8)

    cam2._read_frames(RaceCap(), stop)
    assert cam2._latest_metadata is not None
    assert cam2._latest_metadata.ownership_known is False
    assert cam2._latest_metadata.explicit_exposure is None
    assert cam2._latest_metadata.explicit_auto_exposure is None


def test_request_controls_auto_clears_stale_pending_exposure_and_returns_gen():
    from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON, CameraManager

    cam = CameraManager(device_id=0)
    g0 = cam.request_controls()  # empty early return
    assert isinstance(g0, int) and g0 == 0

    g1 = cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL, exposure=50.0)
    assert isinstance(g1, int) and g1 == 1
    assert cam._pending_controls == {"auto_exposure": CAMERA_AUTO_EXPOSURE_MANUAL, "exposure": 50.0}

    # Queuing AUTO_ON after an unapplied manual batch must pop stale "exposure".
    g2 = cam.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
    assert isinstance(g2, int) and g2 == 2
    assert cam._pending_controls == {"auto_exposure": CAMERA_AUTO_EXPOSURE_ON}

    # Non-finite early return still returns int generation.
    g3 = cam.request_controls(exposure=float("nan"))
    assert isinstance(g3, int) and g3 == 3

    # CameraHub forwards the int generation when camera is attached, None when detached.
    hub_none = CameraHub(CameraHubConfig(device_id=0), camera=None)
    assert hub_none.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_ON) is None
    hub = CameraHub(CameraHubConfig(device_id=0), camera=cam)
    g4 = hub.request_controls(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL, exposure=20.0)
    assert isinstance(g4, int) and g4 == 4


def test_reader_throttles_mjpg_decode_while_draining_grab(monkeypatch):
    from katrain.vision import camera as camera_module
    from katrain.vision.camera import CameraManager

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(camera_module.time, "monotonic", lambda: clock.now)

    cam = CameraManager(device_id=0, warmup_seconds=0.0, min_decode_interval_s=0.08)
    cam._last_demand = clock.now
    stop = threading.Event()
    grabs = 0
    retrieves = 0
    reads = 0

    class SplitCap:
        def grab(self):
            nonlocal grabs
            grabs += 1
            # Advance 0.02s per frame -> 10 frames span 0.18s after frame 1
            if grabs == 10:
                stop.set()
            else:
                clock.now += 0.02
            return True

        def retrieve(self):
            nonlocal retrieves
            retrieves += 1
            return True, np.full((4, 4, 3), retrieves, dtype=np.uint8)

        def read(self):
            nonlocal reads
            reads += 1
            return True, np.zeros((4, 4, 3), dtype=np.uint8)

    cam._read_frames(SplitCap(), stop)
    assert grabs == 10
    # Frame 1 (t=100.00, _latest_frame None) -> decode (last=100.02)
    # Frame 2..4 (t=100.02, 100.04, 100.06) -> throttled
    # Frame 5 (t=100.08) -> still < 0.08 since 100.02 -> throttled
    # Frame 6 (t=100.10) -> >= 0.08 -> decode (last=100.12)
    # Frame 7..9 (t=100.12, 100.14, 100.16) -> throttled
    # Frame 10 (t=100.18) -> < 0.08 -> throttled
    assert 2 <= retrieves <= 4
    assert reads == 0

    # min_decode_interval_s=0.0 disables throttling completely
    cam_unthrottled = CameraManager(device_id=0, warmup_seconds=0.0, min_decode_interval_s=0.0)
    cam_unthrottled._last_demand = clock.now
    stop2 = threading.Event()
    grabs2 = 0
    retrieves2 = 0

    class SplitCap2:
        def grab(self):
            nonlocal grabs2
            grabs2 += 1
            if grabs2 == 5:
                stop2.set()
            return True

        def retrieve(self):
            nonlocal retrieves2
            retrieves2 += 1
            return True, np.zeros((4, 4, 3), dtype=np.uint8)

    cam_unthrottled._read_frames(SplitCap2(), stop2)
    assert grabs2 == 5
    assert retrieves2 == 5

    # 10 FPS camera (0.10s per grab > 0.08s interval) must decode every frame without halving to 5 FPS
    cam_10fps = CameraManager(device_id=0, warmup_seconds=0.0, min_decode_interval_s=0.08)
    cam_10fps._last_demand = clock.now
    stop3 = threading.Event()
    grabs3 = 0
    retrieves3 = 0

    class SlowSplitCap:
        def grab(self):
            nonlocal grabs3
            grabs3 += 1
            clock.now += 0.10
            if grabs3 == 6:
                stop3.set()
            return True

        def retrieve(self):
            nonlocal retrieves3
            retrieves3 += 1
            # Simulate 15ms MJPG decode latency; must not skew VSYNC cadence
            clock.now += 0.015
            return True, np.full((4, 4, 3), retrieves3, dtype=np.uint8)

    cam_10fps._read_frames(SlowSplitCap(), stop3)
    assert grabs3 == 6
    assert retrieves3 == 6


def test_reader_bypasses_decode_throttle_for_fresh_waiters_and_unthrottled_burst(monkeypatch):
    import cv2
    from katrain.vision import camera as camera_module
    from katrain.vision.camera import CameraManager

    clock = SimpleNamespace(now=200.0)
    monkeypatch.setattr(camera_module.time, "monotonic", lambda: clock.now)

    cam = CameraManager(device_id=0, warmup_seconds=0.0, min_decode_interval_s=0.08)
    cam._last_demand = clock.now
    cam._connected = True

    class ControlSplitCap:
        def __init__(self):
            self.grabs = 0
            self.retrieves = 0
            self.props = {
                cv2.CAP_PROP_AUTO_EXPOSURE: 3.0,
                cv2.CAP_PROP_EXPOSURE: 100.0,
            }

        def set(self, prop, value):
            self.props[prop] = float(value)
            return True

        def get(self, prop):
            return float(self.props.get(prop, 0.0))

        def grab(self):
            self.grabs += 1
            return True

        def retrieve(self):
            self.retrieves += 1
            return True, np.full((4, 4, 3), self.retrieves, dtype=np.uint8)

    cap = ControlSplitCap()
    cam._cap = cap

    def run_iterations(n: int):
        stop = threading.Event()
        seen = 0
        orig_grab = cap.grab

        def counting_grab():
            nonlocal seen
            seen += 1
            if seen >= n:
                stop.set()
            return orig_grab()

        cap.grab = counting_grab
        try:
            cam._read_frames(cap, stop)
        finally:
            cap.grab = orig_grab

    # 1. _latest_frame is None forces immediate retrieve on iter 1, then iter 2 throttles
    run_iterations(2)
    assert (cap.grabs, cap.retrieves) == (2, 1)
    assert cam._latest_frame is not None

    # 2. _fresh_waiters > 0 forces immediate retrieve on every iteration
    cam._fresh_waiters = 1
    run_iterations(2)
    assert (cap.grabs, cap.retrieves) == (4, 3)
    cam._fresh_waiters = 0

    # 3. _apply_pending_controls sets _unthrottled_frames_remaining = 4 -> 4 immediate retrieves, then throttle
    cam.request_controls(exposure=120.0)
    cam._apply_pending_controls()
    assert cam._unthrottled_frames_remaining == 4
    run_iterations(6)
    # 4 unthrottled retrieves + 2 throttled grabs
    assert cap.grabs == 10
    assert cap.retrieves == 7
    assert cam._unthrottled_frames_remaining == 0

    # 4. _fresh_after >= _frame_ts forces immediate retrieve once, then throttles once _frame_ts > _fresh_after
    cam._fresh_after = clock.now
    clock.now += 0.001
    run_iterations(2)
    assert cap.grabs == 12
    assert cap.retrieves == 8

    # 5. Pending controls (when _apply_pending_controls is deferred, preserving test_camera_recovery.py:170-180)
    # forces immediate retrieve WITHOUT skipping via continue
    cam.request_controls(exposure=150.0)
    orig_apply = cam._apply_pending_controls
    monkeypatch.setattr(cam, "_apply_pending_controls", lambda: None)
    run_iterations(1)
    monkeypatch.setattr(cam, "_apply_pending_controls", orig_apply)
    assert cap.grabs == 13
    assert cap.retrieves == 9

    # 6. grab_fresh increments and decrements _fresh_waiters in try/finally
    assert cam._fresh_waiters == 0
    cam._frame_ts = clock.now - 10.0
    frame, _, _ = cam.grab_fresh(after_ts=clock.now, settle_ms=0.0, timeout=0.0)
    assert frame is None
    assert cam._fresh_waiters == 0


def test_reader_falls_back_to_read_without_retrieve(monkeypatch):
    from katrain.vision import camera as camera_module
    from katrain.vision.camera import CameraManager

    clock = SimpleNamespace(now=300.0)
    monkeypatch.setattr(camera_module.time, "monotonic", lambda: clock.now)

    cam = CameraManager(device_id=0, warmup_seconds=0.0, min_decode_interval_s=0.08)
    cam._last_demand = clock.now
    stop = threading.Event()
    reads = 0
    grabs = 0

    class LegacyCap:
        def grab(self):
            nonlocal grabs
            grabs += 1
            return True

        def read(self):
            nonlocal reads
            reads += 1
            if reads == 4:
                stop.set()
            return True, np.full((4, 4, 3), reads, dtype=np.uint8)

    cam._read_frames(LegacyCap(), stop)
    assert reads == 4
    assert grabs == 0


def test_camera_open_sets_opencv_single_thread_defensively(monkeypatch):
    import cv2
    from katrain.vision import camera as camera_module
    from katrain.vision.camera import CameraManager

    calls = []
    monkeypatch.setattr(camera_module.cv2, "setNumThreads", lambda n: calls.append(n))

    class MinimalCap:
        opened = True

        def isOpened(self):
            return self.opened

        def set(self, *_args):
            return True

        def get(self, prop):
            if prop == cv2.CAP_PROP_AUTO_EXPOSURE:
                return 3.0
            return 0.0

        def read(self):
            return True, np.zeros((4, 4, 3), dtype=np.uint8)

        def release(self):
            self.opened = False

    monkeypatch.setattr(camera_module.cv2, "VideoCapture", lambda _arg: MinimalCap())
    cam = CameraManager(device_id=0, warmup_seconds=0.0)
    assert cam.open() is True
    cam.close()
    assert calls == [1]

    # Defensive: exception from cv2.setNumThreads must not break open()
    monkeypatch.setattr(
        camera_module.cv2,
        "setNumThreads",
        lambda _n: (_ for _ in ()).throw(RuntimeError("unsupported")),
    )
    cam2 = CameraManager(device_id=0, warmup_seconds=0.0)
    assert cam2.open() is True
    cam2.close()
