"""HTTP-layer tests for the geometry lock endpoint (web env). No camera/board."""

import asyncio
import threading
import time
import uuid
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from katrain.web.api.v1.endpoints import geometry
from katrain.vision.geometry_lock import GeometryLock


class FakeCapture:
    def __init__(self, frames):
        self._frames = frames

    def grab_burst(self, n=8, interval=0.1):
        return list(self._frames)

    def read_frame(self):
        return self._frames[-1].copy() if self._frames else None


class SnapshotCapture:
    """A cached-frame source without the optional connection capability."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.read_calls = 0

    def read_frame(self):
        self.read_calls += 1
        return self.frames.pop(0) if self.frames else None


@pytest.fixture
def snapshot_clock(monkeypatch):
    class Clock:
        now = 10.0

        def __init__(self):
            self.sleeps = []
            self.on_sleep = lambda: None

        def monotonic(self):
            return self.now

        def sleep(self, delay):
            self.sleeps.append(delay)
            self.now += delay
            self.on_sleep()

    clock = Clock()
    monkeypatch.setattr(geometry, "time", clock, raising=False)
    return clock


class SnapshotCamera(FakeCapture):
    def __init__(self):
        super().__init__([np.full((60, 90, 3), 175, np.uint8)])
        self.is_connected = False
        self.open_calls = 0

    def open(self):
        self.open_calls += 1
        self.is_connected = True
        return True

    def close(self):
        self.is_connected = False


class FakeLed:
    def __init__(self):
        self.cleared = False

    def clear(self, *, strict=False):
        self.cleared = True
        return {"ok": True, "connected": True, "shown_at": None, "errors": []}


def _client(capture=None, led=None):
    app = FastAPI()
    app.include_router(geometry.router, prefix="/geometry")
    if capture is not None:
        app.state.capture = capture
    if led is not None:
        app.state.led = led
    return app, TestClient(app)


def _ok_lock(*, out_size=950, M=None, corners=None, points=None):
    return GeometryLock(
        corners=np.asarray(corners if corners is not None else np.zeros((4, 2)), np.float32),
        points=np.asarray(points if points is not None else np.zeros((19, 19, 2)), np.float32),
        xs=np.zeros(19, np.float32),
        ys=np.zeros(19, np.float32),
        M=np.asarray(M if M is not None else np.eye(3), np.float64),
        Minv=np.eye(3),
        out_size=out_size,
        baseline=np.zeros((19, 19, 3), np.float32),
        confidence=0.9,
        nmatch=18,
        empty_black=0,
        empty_white=0,
    )


class TestGeometryEndpoint:
    def test_snapshot_returns_latest_jpeg_without_cache(self):
        first = np.full((60, 90, 3), 25, np.uint8)
        latest = np.full((60, 90, 3), 175, np.uint8)
        app, c = _client(capture=FakeCapture([first, latest]))

        response = c.get("/geometry/snapshot?view=raw&scale=3")

        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        image = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
        assert image.shape[:2] == (20, 30)
        assert abs(float(np.median(image)) - 175) < 3

    def test_snapshot_warped_requires_geometry(self):
        _, c = _client(capture=FakeCapture([np.zeros((60, 90, 3), np.uint8)]))
        assert c.get("/geometry/snapshot?view=warped&scale=2").status_code == 409

    def test_snapshot_retries_busy_frames_and_encodes_latest_once(self, monkeypatch, snapshot_clock):
        latest = np.full((60, 90, 3), 175, np.uint8)
        capture = SnapshotCapture([None, None, latest])
        _, c = _client(capture=capture)
        encode_calls = []
        real_encode = cv2.imencode

        def encode(extension, frame, options):
            encode_calls.append((extension, frame.shape, options))
            return real_encode(extension, frame, options)

        monkeypatch.setattr(cv2, "imencode", encode)

        response = c.get("/geometry/snapshot?view=raw&scale=3")

        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        image = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
        assert image.shape[:2] == (20, 30)
        assert abs(float(np.median(image)) - 175) < 3
        assert capture.read_calls == 3
        assert snapshot_clock.sleeps == pytest.approx([0.025, 0.025])
        assert encode_calls == [(".jpg", (20, 30, 3), [cv2.IMWRITE_JPEG_QUALITY, 65])]

    def test_snapshot_permanent_unavailability_has_one_bounded_retry_budget(self, snapshot_clock):
        capture = SnapshotCapture([])
        _, c = _client(capture=capture)

        response = c.get("/geometry/snapshot")

        assert response.status_code == 503
        assert response.json()["detail"] == "camera_frame_not_available"
        assert sum(snapshot_clock.sleeps) == pytest.approx(0.2)
        assert all(0 < delay <= 0.025 for delay in snapshot_clock.sleeps)
        assert 2 <= capture.read_calls <= 10

    @pytest.mark.parametrize("connection_is_method", [False, True])
    def test_snapshot_known_disconnect_never_reads_or_reopens(self, connection_is_method, snapshot_clock):
        camera = SnapshotCamera()
        capture = SimpleNamespace(
            is_connected=(lambda: False) if connection_is_method else False,
            # A disconnected camera's cached-frame API can reopen internally.
            read_frame=lambda: camera.open() and camera.read_frame(),
        )
        _, c = _client(capture=capture)

        response = c.get("/geometry/snapshot")

        assert response.status_code == 503
        assert camera.open_calls == 0
        assert snapshot_clock.sleeps == []

    def test_snapshot_succeeds_while_hub_grab_fresh_is_busy(self, snapshot_clock):
        from katrain.web.core.camera_hub import CameraHub, CameraHubConfig

        entered, release = threading.Event(), threading.Event()

        class BusyCamera(SnapshotCamera):
            def grab_fresh(self, **kwargs):
                entered.set()
                assert release.wait(2)
                return self.read_frame(), 7, 123.0

        camera = BusyCamera()
        hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
        hub.start()
        results = []
        fresh = threading.Thread(target=lambda: results.append(hub.grab_fresh()))
        try:
            fresh.start()
            assert entered.wait(1)
            _, c = _client(capture=hub)

            response = c.get("/geometry/snapshot?scale=3")

            assert response.status_code == 200
            image = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
            assert image.shape[:2] == (20, 30)
            assert abs(float(np.median(image)) - 175) < 3
            assert snapshot_clock.sleeps == []
            assert camera.open_calls == 1
        finally:
            release.set()
            fresh.join(2)
            assert results[0][1:] == (7, 123.0)
            hub.stop()

    def test_snapshot_retries_real_hub_while_lifecycle_lock_is_busy(self, snapshot_clock):
        from katrain.web.core.camera_hub import CameraHub, CameraHubConfig

        entered, release = threading.Event(), threading.Event()
        camera = SnapshotCamera()
        hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
        hub.start()

        def hold_lifecycle():
            with hub._lifecycle_lock:
                entered.set()
                assert release.wait(2)

        holder = threading.Thread(target=hold_lifecycle)

        def release_lifecycle():
            release.set()
            holder.join(1)
            assert not holder.is_alive()

        snapshot_clock.on_sleep = release_lifecycle
        try:
            holder.start()
            assert entered.wait(1)
            _, c = _client(capture=hub)

            response = c.get("/geometry/snapshot?scale=3")

            assert response.status_code == 200
            image = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
            assert image.shape[:2] == (20, 30)
            assert abs(float(np.median(image)) - 175) < 3
            assert snapshot_clock.sleeps == pytest.approx([0.025])
            assert camera.open_calls == 1
        finally:
            release.set()
            holder.join(2)
            hub.stop()

    def test_snapshot_usb_paused_hub_is_not_read_or_reopened(self, monkeypatch, snapshot_clock):
        from katrain.web.core.camera_hub import CameraHub, CameraHubConfig

        camera = SnapshotCamera()
        hub = CameraHub(CameraHubConfig(device_id=uuid.uuid4().hex), camera=camera)
        hub.start()
        reads = []
        read_frame = hub.read_frame
        monkeypatch.setattr(hub, "read_frame", lambda: reads.append(True) or read_frame())
        try:
            assert hub.begin_usb_recovery(timeout=0.5)
            _, c = _client(capture=hub)

            response = c.get("/geometry/snapshot")

            assert response.status_code == 503
            assert reads == []
            assert camera.open_calls == 1
            assert snapshot_clock.sleeps == []
        finally:
            hub.stop()

    @pytest.mark.parametrize("change", ["lock", "phase", "revision"])
    @pytest.mark.parametrize("acquisition_exit", ["frame", "unavailable", "disconnected"])
    def test_snapshot_warped_revalidates_geometry_on_every_acquisition_exit(
        self, change, acquisition_exit, monkeypatch, snapshot_clock
    ):
        calibration = SimpleNamespace(current_lock=_ok_lock(), phase="ready", revision=7)
        calibration.status = lambda: {
            "phase": calibration.phase,
            "geometry_revision": calibration.revision,
        }

        def invalidate():
            if change == "lock":
                calibration.current_lock = _ok_lock()
            elif change == "phase":
                calibration.phase = "flashing_corners"
            else:
                calibration.revision += 1

        frames = [None, np.zeros((60, 90, 3), np.uint8)] if acquisition_exit == "frame" else []
        capture = SnapshotCapture(frames)
        if acquisition_exit == "disconnected":
            capture.is_connected = lambda: invalidate() or False
        else:
            snapshot_clock.on_sleep = invalidate
        app, c = _client(capture=capture)
        app.state.geometry_calibration = calibration
        encoded = []
        monkeypatch.setattr(geometry, "_encode_warped_frame", lambda *args: encoded.append(True) or b"jpeg")

        response = c.get("/geometry/snapshot?view=warped&revision=7")

        assert response.status_code == 409
        assert response.json()["detail"] == "geometry_not_available"
        assert encoded == []

    def test_preflight_requires_camera_model_and_recognition_capabilities(self):
        class Calibration:
            def preflight(self):
                return {
                    "ready": True,
                    "reason": None,
                    "status": {"phase": "ready", "capabilities": {"camera_ready": True}},
                }

        app, c = _client()
        app.state.geometry_calibration = Calibration()
        app.state.vision = SimpleNamespace(
            refresh_status=lambda: None,
            _latest_status=SimpleNamespace(model_ready=True, recognition_ready=False),
        )
        result = c.post("/geometry/preflight")
        assert result.status_code == 200
        assert result.json()["ready"] is False
        assert result.json()["status"]["capabilities"]["recognition_ready"] is False

    def test_preflight_busy_is_conflict(self):
        from katrain.web.core.geometry_calibration_service import CalibrationBusy

        class Calibration:
            def preflight(self):
                raise CalibrationBusy("geometry operation in progress")

        app, c = _client()
        app.state.geometry_calibration = Calibration()
        assert c.post("/geometry/preflight").status_code == 409

    def test_preflight_never_reports_ready_without_a_confirmed_lock(self):
        class Calibration:
            def preflight(self):
                return {
                    "ready": True,
                    "reason": None,
                    "status": {
                        "phase": "ready",
                        "locked": False,
                        "session_calibrated": False,
                        "capabilities": {"camera_ready": True},
                    },
                }

        app, c = _client()
        app.state.geometry_calibration = Calibration()
        app.state.vision = SimpleNamespace(
            refresh_status=lambda: None,
            _latest_status=SimpleNamespace(model_ready=True, recognition_ready=True),
        )
        assert c.post("/geometry/preflight").json()["ready"] is False

    def test_preflight_reports_ready_with_confirmed_lock_and_live_capabilities(self):
        class Calibration:
            def preflight(self):
                return {
                    "ready": True,
                    "reason": None,
                    "status": {
                        "phase": "ready",
                        "locked": True,
                        "session_calibrated": True,
                        "capabilities": {"camera_ready": True},
                    },
                }

        app, c = _client()
        app.state.geometry_calibration = Calibration()
        app.state.vision = SimpleNamespace(
            refresh_status=lambda: None,
            _latest_status=SimpleNamespace(model_ready=True, recognition_ready=True),
        )
        result = c.post("/geometry/preflight")
        assert result.status_code == 200
        assert result.json()["ready"] is True

    def test_async_calibration_start_and_status(self):
        class FakeCalibration:
            def __init__(self):
                self.started = None

            def start(self, *, trigger, empty_confirmed):
                self.started = (trigger, empty_confirmed)

            def status(self):
                return {"phase": "flashing_corners", "progress": {"current": 2, "total": 13}}

        app, c = _client(capture=FakeCapture([]), led=FakeLed())
        calibration = FakeCalibration()
        app.state.geometry_calibration = calibration

        response = c.post("/geometry/calibrate", json={"trigger": "auto", "empty_confirmed": True})

        assert response.status_code == 202
        assert calibration.started == ("auto", True)
        assert c.get("/geometry/status").json()["phase"] == "flashing_corners"

    def test_confirm_existing_geometry(self):
        class FakeCalibration:
            def __init__(self):
                self.confirmed = False

            def confirm_existing(self):
                self.confirmed = True
                return {"phase": "ready", "session_calibrated": True}

        app, c = _client()
        calibration = FakeCalibration()
        app.state.geometry_calibration = calibration

        response = c.post("/geometry/confirm-existing")

        assert response.status_code == 200
        assert response.json()["phase"] == "ready"
        assert calibration.confirmed is True

    def test_confirm_existing_returns_404_without_calibration_service(self):
        _, c = _client()

        response = c.post("/geometry/confirm-existing")

        assert response.status_code == 404

    def test_confirm_existing_maps_rejection_to_conflict(self):
        class RejectingCalibration:
            def confirm_existing(self):
                raise ValueError("existing geometry can only be confirmed after restart")

        app, c = _client()
        app.state.geometry_calibration = RejectingCalibration()

        response = c.post("/geometry/confirm-existing")

        assert response.status_code == 409
        assert response.json()["detail"] == "existing geometry can only be confirmed after restart"

    def test_404_without_capture(self):
        _, c = _client()
        assert c.post("/geometry/lock").status_code == 404

    def test_status_unlocked(self):
        _, c = _client(capture=FakeCapture([]))
        assert c.get("/geometry/status").json() == {
            "locked": False,
            "capabilities": {"led_ready": None},
        }

    @pytest.mark.parametrize("board_connected", [True, False, None])
    def test_status_without_capture_preserves_board_a_cache(self, board_connected):
        from types import SimpleNamespace

        led = SimpleNamespace(is_connected=lambda: True, is_board_connected=lambda: board_connected)
        _, client = _client(led=led)
        body = client.get("/geometry/status").json()
        assert body["locked"] is False
        assert body["capabilities"]["led_ready"] is board_connected

    def test_no_frames(self):
        _, c = _client(capture=FakeCapture([]), led=FakeLed())
        body = c.post("/geometry/lock").json()
        assert body["ok"] is False and body["reason"] == "no_frames"

    def test_success_path_clears_led_and_sets_state(self, monkeypatch):
        led = FakeLed()
        app, c = _client(capture=FakeCapture([np.zeros((4, 4, 3), np.uint8)]), led=led)
        monkeypatch.setattr("katrain.vision.geometry_lock.lock_geometry_from_frames", lambda frames: _ok_lock())
        monkeypatch.setattr("katrain.vision.geometry_lock.save_geometry_lock", lambda lock, path: None)
        body = c.post("/geometry/lock").json()
        assert body["ok"] is True and body["confidence"] == 0.9
        assert led.cleared is True
        assert getattr(app.state, "geometry", None) is not None

    def test_non_empty_baseline_rejected(self, monkeypatch):
        lock = _ok_lock()
        lock.empty_black = 5  # board not actually empty
        app, c = _client(capture=FakeCapture([np.zeros((4, 4, 3), np.uint8)]), led=FakeLed())
        monkeypatch.setattr("katrain.vision.geometry_lock.lock_geometry_from_frames", lambda frames: lock)
        body = c.post("/geometry/lock").json()
        assert body["ok"] is False and body["reason"] == "non_empty_baseline"

    def test_low_confidence_does_not_replace_existing_lock(self, monkeypatch):
        lock = _ok_lock()
        lock.confidence = 0.4
        saved = False

        def record_save(_lock, _path):
            nonlocal saved
            saved = True

        app, c = _client(capture=FakeCapture([np.zeros((4, 4, 3), np.uint8)]), led=FakeLed())
        monkeypatch.setattr("katrain.vision.geometry_lock.lock_geometry_from_frames", lambda frames: lock)
        monkeypatch.setattr("katrain.vision.geometry_lock.save_geometry_lock", record_save)

        body = c.post("/geometry/lock").json()

        assert body["ok"] is False and body["reason"] == "low_confidence"
        assert saved is False
        assert getattr(app.state, "geometry", None) is None

    def test_layout_returns_human_oriented_grid(self):
        corners = np.array([[10, 20], [1900, 30], [1880, 1050], [15, 1040]], np.float32)
        points = np.arange(19 * 19 * 2, dtype=np.float32).reshape(19, 19, 2)
        lock = _ok_lock(corners=corners, points=points)

        class FakeCalibration:
            current_lock = lock

            def status(self):
                return {"phase": "ready", "geometry_revision": 1}

        app, c = _client(capture=FakeCapture([np.zeros((1080, 1920, 3), np.uint8)]))
        app.state.geometry_calibration = FakeCalibration()

        response = c.get("/geometry/layout")

        assert response.status_code == 200
        body = response.json()
        assert body["frame"] == {"width": 1920, "height": 1080}
        assert [corner["label"] for corner in body["corners"]] == ["左上", "右上", "右下", "左下"]
        assert body["corners"][0]["row"] == 0 and body["corners"][0]["col"] == 0
        assert body["corners"][1]["row"] == 0 and body["corners"][1]["col"] == 18
        assert len(body["points"]) == 19 and len(body["points"][0]) == 19
        assert body["points"][18][18] == points[18, 18].tolist()
        assert body["revision"] == 1
        assert body["stale"] is False

    def test_layout_retains_old_geometry_when_degraded(self):
        lock = _ok_lock()

        class FakeCalibration:
            current_lock = lock

            def status(self):
                return {"phase": "degraded", "geometry_revision": 4}

        app, c = _client(capture=FakeCapture([np.zeros((10, 20, 3), np.uint8)]))
        app.state.geometry_calibration = FakeCalibration()

        body = c.get("/geometry/layout").json()

        assert body["phase"] == "degraded"
        assert body["stale"] is True
        assert body["revision"] == 4

    def test_layout_returns_409_without_geometry(self):
        _, c = _client(capture=FakeCapture([np.zeros((10, 20, 3), np.uint8)]))

        response = c.get("/geometry/layout")

        assert response.status_code == 409
        assert response.json()["detail"] == "geometry_not_available"

    def test_encode_warped_frame_adds_board_margin(self):
        # Preview warp matches the recognition path (warp_with_margin, DEFAULT_MARGIN_CELLS=1):
        # a 1-cell board margin is padded on each side so the 俯视矫正 view shows wood around the
        # grid instead of the grid flush to the edge. pad = round(1*(out_size-1)/18).
        from katrain.vision.config import DEFAULT_MARGIN_CELLS
        from katrain.vision.warp import margin_px_for

        frame = np.zeros((72, 128, 3), np.uint8)
        lock = _ok_lock(out_size=64, M=np.eye(3))
        pad = margin_px_for(64, DEFAULT_MARGIN_CELLS)

        jpeg = geometry._encode_warped_frame(frame, lock)
        decoded = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)

        assert pad > 0
        assert decoded.shape[:2] == (64 + 2 * pad, 64 + 2 * pad)

    def test_encode_warped_frame_scale_halves_the_preview(self):
        # 标定屏只显示 ~514 px 宽:按屏上尺寸编码,浏览器不再在主线程上解码 1056 方图(RK3562 实测)。
        from katrain.vision.config import DEFAULT_MARGIN_CELLS
        from katrain.vision.warp import margin_px_for

        frame = np.zeros((72, 128, 3), np.uint8)
        lock = _ok_lock(out_size=64, M=np.eye(3))
        full = 64 + 2 * margin_px_for(64, DEFAULT_MARGIN_CELLS)

        jpeg = geometry._encode_warped_frame(frame, lock, scale=2)
        decoded = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)

        assert decoded.shape[:2] == (full // 2, full // 2)

    def test_warped_stream_returns_409_without_geometry(self):
        _, c = _client(capture=FakeCapture([np.zeros((10, 20, 3), np.uint8)]))

        response = c.get("/geometry/warped-stream")

        assert response.status_code == 409
        assert response.json()["detail"] == "geometry_not_available"

    def test_relocate_returns_status(self):
        class FakeCalibration:
            def relocate(self, *, trigger):
                assert trigger == "manual"
                return {"phase": "ready", "session_calibrated": True}

        app, c = _client()
        app.state.geometry_calibration = FakeCalibration()

        response = c.post("/geometry/relocate")

        assert response.status_code == 200
        assert response.json()["phase"] == "ready"

    def test_relocate_conflicts_while_calibrating(self):
        from katrain.web.core.geometry_calibration_service import CalibrationBusy

        class BusyCalibration:
            def relocate(self, *, trigger):
                raise CalibrationBusy("geometry calibration already running")

        app, c = _client()
        app.state.geometry_calibration = BusyCalibration()

        assert c.post("/geometry/relocate").status_code == 409

    def test_relocate_reports_a_reason_when_the_frame_has_no_board(self):
        class NoBoardCalibration:
            def relocate(self, *, trigger):
                raise ValueError("no_board_detected")

        app, c = _client()
        app.state.geometry_calibration = NoBoardCalibration()

        response = c.post("/geometry/relocate")

        assert response.status_code == 400
        assert response.json()["detail"] == "no_board_detected"

    def test_relocate_returns_404_without_calibration_service(self):
        _, c = _client()
        assert c.post("/geometry/relocate").status_code == 404


def test_stream_interval_throttles_only_during_active_calibration():
    # The raw preview drops to ~2fps while a calibration is running so its JPEG
    # encode/decode stops competing with the flash-loop capture + status poll
    # (the kiosk "卡顿"); it stays at 5fps the rest of the time.
    assert geometry._stream_interval_s("flashing_corners") == pytest.approx(0.5)
    assert geometry._stream_interval_s("verifying") == pytest.approx(0.5)
    assert geometry._stream_interval_s("building_baseline") == pytest.approx(0.5)
    assert geometry._stream_interval_s("ready") == pytest.approx(0.2)
    assert geometry._stream_interval_s("required") == pytest.approx(0.2)
    assert geometry._stream_interval_s("") == pytest.approx(0.2)
    assert geometry._stream_interval_s("converging_exposure") == pytest.approx(0.5)


async def _measure_concurrent_probe(started_at: float, delay_s: float = 0.01) -> float:
    await asyncio.sleep(delay_s)
    return time.monotonic() - started_at


def _extract_mjpeg_jpeg(part: bytes) -> np.ndarray:
    assert part.startswith(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: ")
    header, body = part.split(b"\r\n\r\n", 1)
    assert header
    assert body.endswith(b"\r\n")
    payload = body[:-2]
    image = cv2.imdecode(np.frombuffer(payload, np.uint8), cv2.IMREAD_COLOR)
    assert image is not None
    return image


async def _run_while_probing(coro):
    started_at = time.monotonic()
    task = asyncio.create_task(coro)
    probe_task = asyncio.create_task(_measure_concurrent_probe(started_at))
    try:
        probe_elapsed = await probe_task
        assert probe_elapsed < 0.05
        assert not task.done()
        return await task
    finally:
        if not task.done():
            task.cancel()
            try:
                await task
            except BaseException:
                pass


def _install_slow_hooks(monkeypatch, frame: np.ndarray, slow_stage: str):
    worker_threads: list[int] = []
    real_imencode = cv2.imencode
    real_encode_warped = geometry._encode_warped_frame

    class SlowCapture:
        def read_frame(self):
            if slow_stage == "read_frame":
                worker_threads.append(threading.get_ident())
                time.sleep(0.25)
            return frame.copy()

    def slow_imencode(extension, image, options):
        if slow_stage == "imencode":
            worker_threads.append(threading.get_ident())
            time.sleep(0.25)
        return real_imencode(extension, image, options)

    def slow_encode_warped(src_frame, src_lock, scale=1):
        if slow_stage == "encode_warped":
            worker_threads.append(threading.get_ident())
            time.sleep(0.25)
        return real_encode_warped(src_frame, src_lock, scale)

    monkeypatch.setattr(cv2, "imencode", slow_imencode)
    monkeypatch.setattr(geometry, "_encode_warped_frame", slow_encode_warped)
    return SlowCapture(), worker_threads


class TestGeometryAsyncNonBlocking:
    @pytest.mark.parametrize("slow_stage", ["read_frame", "imencode"])
    async def test_stream_does_not_block_event_loop(self, slow_stage, monkeypatch):
        loop_thread_id = threading.get_ident()
        capture, worker_threads = _install_slow_hooks(monkeypatch, np.full((40, 60, 3), 180, np.uint8), slow_stage)

        app = FastAPI()
        app.include_router(geometry.router, prefix="/geometry")
        app.state.capture = capture
        request = Request({"type": "http", "app": app})

        response = await geometry.geometry_stream(request, scale=2)
        try:
            part = await _run_while_probing(anext(response.body_iterator))
            image = _extract_mjpeg_jpeg(part)
            assert image.shape[:2] == (20, 30)
            assert len(worker_threads) == 1
            assert worker_threads[0] != loop_thread_id
        finally:
            await response.body_iterator.aclose()

    @pytest.mark.parametrize("slow_stage", ["read_frame", "encode_warped"])
    async def test_warped_stream_does_not_block_event_loop(self, slow_stage, monkeypatch):
        loop_thread_id = threading.get_ident()
        capture, worker_threads = _install_slow_hooks(monkeypatch, np.full((72, 128, 3), 120, np.uint8), slow_stage)

        app = FastAPI()
        app.include_router(geometry.router, prefix="/geometry")
        app.state.capture = capture
        app.state.geometry = _ok_lock(out_size=64, M=np.eye(3))

        async def never_disconnect():
            await asyncio.Event().wait()
            return {"type": "http.disconnect"}

        request = Request({"type": "http", "app": app}, receive=never_disconnect)
        response = await geometry.geometry_warped_stream(request, scale=2)
        try:
            part = await _run_while_probing(anext(response.body_iterator))
            image = _extract_mjpeg_jpeg(part)
            assert image.shape[0] > 0 and image.shape[1] > 0
            assert len(worker_threads) == 1
            assert worker_threads[0] != loop_thread_id
        finally:
            await response.body_iterator.aclose()

    async def test_layout_does_not_block_event_loop(self, monkeypatch):
        loop_thread_id = threading.get_ident()
        capture, worker_threads = _install_slow_hooks(monkeypatch, np.zeros((1080, 1920, 3), np.uint8), "read_frame")

        app = FastAPI()
        app.include_router(geometry.router, prefix="/geometry")
        app.state.capture = capture
        app.state.geometry = _ok_lock()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await _run_while_probing(client.get("/geometry/layout"))
            assert response.status_code == 200
            assert response.json()["frame"] == {"width": 1920, "height": 1080}
            assert len(worker_threads) == 1
            assert worker_threads[0] != loop_thread_id

    async def test_layout_returns_503_when_frame_unavailable_async(self):
        app = FastAPI()
        app.include_router(geometry.router, prefix="/geometry")
        app.state.capture = SnapshotCapture([None])
        app.state.geometry = _ok_lock()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await client.get("/geometry/layout")

        assert response.status_code == 503
        assert response.json()["detail"] == "camera_frame_not_available"

    @pytest.mark.parametrize(
        ("view", "slow_stage"),
        [
            ("raw", "read_frame"),
            ("raw", "imencode"),
            ("warped", "encode_warped"),
        ],
    )
    async def test_snapshot_does_not_block_event_loop(self, view, slow_stage, monkeypatch):
        loop_thread_id = threading.get_ident()
        capture, worker_threads = _install_slow_hooks(monkeypatch, np.full((72, 128, 3), 160, np.uint8), slow_stage)

        app = FastAPI()
        app.include_router(geometry.router, prefix="/geometry")
        app.state.capture = capture
        if view == "warped":
            app.state.geometry = _ok_lock(out_size=64, M=np.eye(3))

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            response = await _run_while_probing(client.get(f"/geometry/snapshot?view={view}&scale=2"))
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-store"
            decoded = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_COLOR)
            assert decoded is not None
            assert len(worker_threads) == 1
            assert worker_threads[0] != loop_thread_id

    def test_capture_and_encode_helpers_handle_missing_and_failed_frames(self, monkeypatch):
        assert geometry._capture_and_encode_stream_frame(SnapshotCapture([None]), 1) is None
        assert geometry._capture_and_encode_warped_frame(SnapshotCapture([None]), _ok_lock(), 1) is None

        monkeypatch.setattr(cv2, "imencode", lambda *_args: (False, None))
        assert geometry._capture_and_encode_stream_frame(SnapshotCapture([np.zeros((20, 30, 3), np.uint8)]), 1) is None

    async def test_stream_skips_none_frames_and_preserves_jpeg_quality(self, monkeypatch):
        encode_options = []
        real_imencode = cv2.imencode

        def record_imencode(extension, image, options):
            encode_options.append((extension, options))
            return real_imencode(extension, image, options)

        monkeypatch.setattr(cv2, "imencode", record_imencode)
        monkeypatch.setattr(geometry, "_STREAM_INTERVAL_IDLE_S", 0.001)

        app = FastAPI()
        app.include_router(geometry.router, prefix="/geometry")
        app.state.capture = SnapshotCapture([None, np.full((20, 30, 3), 90, np.uint8)])
        request = Request({"type": "http", "app": app})

        response = await geometry.geometry_stream(request, scale=1)
        try:
            part = await asyncio.wait_for(anext(response.body_iterator), timeout=1.0)
            image = _extract_mjpeg_jpeg(part)
            assert image.shape[:2] == (20, 30)
            assert encode_options == [(".jpg", [cv2.IMWRITE_JPEG_QUALITY, 65])]
        finally:
            await response.body_iterator.aclose()

    async def test_warped_stream_stops_when_disconnected(self):
        app = FastAPI()
        app.include_router(geometry.router, prefix="/geometry")
        app.state.capture = SnapshotCapture([np.zeros((20, 30, 3), np.uint8)])
        app.state.geometry = _ok_lock(out_size=64, M=np.eye(3))

        async def disconnected():
            return {"type": "http.disconnect"}

        request = Request({"type": "http", "app": app}, receive=disconnected)
        response = await geometry.geometry_warped_stream(request, scale=1)
        chunks = [chunk async for chunk in response.body_iterator]
        assert chunks == []
