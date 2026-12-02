# Dual-Stream Exposure, Ambient-Decoupled LED Brightness & Capture Sync Implementation Plan (Rev 3)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Resolve the exposure-vs-LED brightness contradiction so inference and training capture share glare-safe board-ROI software AE with zero added inference latency and strictly active-camera-only execution, while LED brightness tracks true ambient light cleanly, eliminating green-LED capture misses (`kifu_179355/frame_002`) and spurious `board_lost` churn.

**Architecture:** Instead of hardware per-frame alternating exposure (which fails on HBV UVC 1–3 frame pipeline lag and breaks `FrameAverager(n=8)`), lock the shared `CameraHub` stream into calibrated V4L2 Manual Mode (`exposure_auto=1`, `exposure_absolute` clamped to `[2, 1250]`, without clobbering `gain`) driven by board-ROI software AE + `::4` single-pass per-cell highlight protection, and attach exact explicitly-set `(exposure, auto_exposure, gain)` to `FrameMetadata` so LED brightness control decodes true ambient light (`E_amb`) in O(1) microseconds with zero inference penalty (`< 0.05 ms`/frame). Synchronize external capture (`baipu_session_watch.py`) on hardware-ACKed LED guidance state (`GET /api/v1/led/guidance`) during active sessions only, and allow `CameraHub.grab_fresh` to run outside `_lifecycle_lock` with USB-recovery abort wakeup while preserving `read_frame` / `stop()` lifecycle contracts.

**Tech Stack:** Python 3.11 (FastAPI, OpenCV V4L2/UVC, NumPy), systemd drop-in (`20-vision-led.conf`), pytest.

**Spec / Evidence Baseline:**
- Live RK3562 UVC controls (`v4l2-ctl -d /dev/video0 --list-ctrls-menus`): `exposure_auto` (`1=Manual`, `3=Aperture Priority`), `exposure_absolute` (`min=2, max=1250, step=1, default=166`), `gain` (`min=0, max=128, default=64`), `exposure_auto_priority=0`.
- Existing docs & test invariants: `docs/known-issue-overexposure.md`, `tests/web_ui/test_led_brightness_loop.py` (`LED_GLOW_RELATCH = (0.5, 2.0)`, `RECOGNISABLE_GLOW = 35_000.0`, `UNRECOGNISABLE_GLOW = 60_000.0`), `tests/test_led_api.py`, `tests/test_camera_hub.py`, `tests/test_geometry_api.py`, `tests/test_led_geometry_calibrator.py`, `tests/test_vision/test_auto_exposure.py`.

## Global Constraints

1. **Zero Inference Latency Tax:** Never toggle V4L2 `exposure_auto` or alternate `exposure_absolute` per frame during active stone recognition (`worker_inprocess._loop`); compute `max_cell_clip_frac` directly inside the existing `inner[::4, ::4]` single grayscale pass (`< 0.05 ms`/frame on RK3562); wait `UVC_SETTLE_FRAMES = 3` cleanly after any bounded AE step before feeding `FrameAverager(n=8)` or `ReferenceFrame`.
2. **UVC Hardware Bounds & Stale Shadow Safety:** On RK3562 HBV UVC, `exposure_absolute` valid bounds `[2, 1250]` must be passed explicitly from worker config (keeping `ExposureController` class defaults `min_exposure=1.0, max_exposure=5000.0` unchanged). Never replay or use a pre-actuation shadow readback (`166`/`5000` left over from `exposure_auto=3`) to seed `ExposureController` or compute ambient light, and never unconditionally call `cap.get(CAP_PROP_GAIN)` in `_apply_pending_controls` unless `"gain"` is explicitly requested.
3. **Nighttime White-Stone Safety Ceiling:** Preserve `LED_GLOW_TARGET = 35_000.0`, `LED_GLOW_RELATCH = (0.5, 2.0)`, `guidance.json` exact JSON keys (`{"guidance_scale", "settled", "settled_score"}`), and the `UNRECOGNISABLE_GLOW = 60_000.0` ADU ceiling at night.
4. **Train == Serve Photometric Fidelity:** Training captures (`/api/v1/geometry/stream`, `CaptureService`, `baipu_capture`) and live inference (`InProcessAdapter`) share the same glare-safe `CameraHub` stream.
5. **Preserve Existing Test Contracts:** Preserve `test_led_brightness_loop.py`, `test_auto_exposure.py` defaults & `test_margin_is_excluded` & `test_pending_controls_applied_and_verified`, `test_led_api.py:/led/status` exact dict equality, `test_led_geometry_calibrator.py:174-254`, `test_vision/test_sync.py`, `test_vision/test_reference_frame.py`, `test_vision/test_local_confirmation_window.py`, `test_physical_move_safety_acceptance.py`, and `CameraHub` lifecycle/USB-recovery isolation tests (`test_camera_hub.py:96-111, 172-254`).
6. **Active-Camera-Only Activation:** Zero background AE/exposure daemon threads. Software AE, startup manual exposure calibration probe, `meter_brightness`, and `ambient_proxy` telemetry MUST run ONLY inside `worker_inprocess._loop` AFTER `if not self.needs_frames(): continue` (never when idle on launcher/home/screen-play/paused). On `was_idle -> active` transitions, reset transient AE streak/probe state. On the Mac watcher (`baipu_session_watch.py`), `/api/v1/led/guidance` polling MUST run ONLY while an active baipu capture session is running (`start_capture` -> `stop_capture`).

---

### Task 1: Non-Blocking Concurrent `CameraHub.grab_fresh`, USB-Recovery Abort Wakeup & Transient Dropout Guard

**Files:**
- Modify: `katrain/vision/camera.py` (around `grab_fresh` at `:839`, `_grab_abort`, `abort_grab_fresh`)
- Modify: `katrain/web/core/camera_hub.py:51-125, 253-280, 305-370`
- Modify: `katrain/vision/worker_inprocess.py:2632-2665` (transient `frame is None` guard, leaving `SyncStateMachine` default `absent_board_lost_frames=1` intact)
- Modify & Test: `tests/test_camera_hub.py`, `tests/test_geometry_api.py:185-225`, `tests/test_led_geometry_calibrator.py:174-254`, `tests/test_vision/test_sync.py`, `tests/test_vision/test_usb_recovery_barrier.py`, `tests/test_physical_move_safety_acceptance.py`

**Interfaces:**
- `CameraManager` adds `self._grab_abort = threading.Event()` (cleared in `_open_locked`) and `abort_grab_fresh() -> None` setting `_grab_abort`; `grab_fresh(...)` waits on `_grab_abort.wait(...)` and exits immediately if aborted.
- `CameraHub` introduces `self._reads_cond = threading.Condition()` and `self._active_grabs = 0`:
  - `read_frame*` and `is_frame_metadata_current` keep using `self._lifecycle_lock.acquire(blocking=False)` (preserving `test_camera_hub.py:96-111`, `244-254`, and `tests/test_led_geometry_calibrator.py:174-254`!).
  - `grab_fresh(after_ts, settle_ms, timeout)`: acquires `_lifecycle_lock` with `timeout`, checks `_can_read()`, increments `_active_grabs += 1`, **releases `_lifecycle_lock`**, calls `self._camera.grab_fresh(...)`, and decrements `_active_grabs` (notifying `_reads_cond`) in `finally`. Preserves `test_camera_hub.py:172-241`!
  - `stop()` and `_ack_usb_recovery()` hold `_lifecycle_lock`, call `abort_grab_fresh()` if available on `self._camera`, wait on `_reads_cond` for `_active_grabs == 0` (bounded by remaining budget/timeout), THEN call `_camera.close()`.
- In `worker_inprocess.py:2632-2665`: track `_consecutive_none_frames` (reset on non-`None` frame and idle). Reset `self._averager.reset()` and `self._frame_usable = False` on frame 1 of `frame is None`; emit `board_detected=False` into `_sync.update` only once `_consecutive_none_frames >= 3`.

- [ ] **Step 1: Update & add concurrency tests** (`tests/test_camera_hub.py`, `tests/test_geometry_api.py:185-225`).
- [ ] **Step 2: Run targeted pytest to confirm RED**.
- [ ] **Step 3: Implement `_grab_abort`, `_active_grabs` draining in `CameraHub`, and transient `None`-frame guard in `worker_inprocess.py`**.
- [ ] **Step 4: Run pytest across `test_camera_hub.py`, `test_geometry_api.py`, `test_led_geometry_calibrator.py`, `test_vision/test_sync.py`, `test_vision/test_usb_recovery_barrier.py`, and `test_physical_move_safety_acceptance.py` to confirm GREEN**.

---

### Task 2: Exposure Metadata, Zero-Overhead Single-Pass `meter_brightness`, RK3562 Safe Startup Probe & Active-Camera-Only Software AE

**Files:**
- Modify: `katrain/vision/camera.py:122-135, 200-210, 295-375, 592-629, 730-835`
- Modify: `katrain/vision/auto_exposure.py:27-170`
- Modify: `katrain/vision/worker_inprocess.py:335-395, 885-920, 1095-1135, 1412-1445, 1785-1970, 2750-3085`
- Modify: `katrain/vision/worker.py:149-156, 967-995`
- Test: `tests/test_vision/test_auto_exposure.py`, `tests/test_vision/test_reference_frame.py`, `tests/test_vision/test_local_confirmation_window.py`, `tests/test_vision/test_worker_safety.py`

**Interfaces:**
- `FrameMetadata` appends `exposure: float | None = None`, `auto_exposure: float | None = None`, `gain: float | None = None` **after** `advisory: bool = False`.
- `CameraManager` tracks `_explicit_exposure`, `_explicit_auto_exposure`, `_explicit_gain` (reset to `None` in `_open_locked()` when hardware AE / `hardware_auto_then_lock` runs), and inside `_apply_pending_controls()` ONLY accesses/verifies keys explicitly present in `pending`.
- `BrightnessStats` appends `max_cell_clip_frac: float = 0.0`. `meter_brightness` computes `max_cell_clip_frac` strictly on the existing `gray` (`inner[::4, ::4]`) array (trimmed to `(gh // grid_size) * grid_size`, fallback `clip_frac` if smaller), zero extra `::2` `cvtColor` and 100% off-board margin immune.
- `ExposureController` keeps defaults `min_exposure=1.0, max_exposure=5000.0`, adds optional `max_cell_clip_frac=0.25, glare_hold_evals=4`, re-clamps post-quantize inside `[min_exposure, max_exposure]`, and provides `compute_ambient_proxy(...)`.
- `worker_inprocess`: Linux passes `min_exposure=2.0, max_exposure=1250.0, seed_exposure=166.0`; ALL AE + probe + `meter_brightness` run strictly after `if not self.needs_frames(): continue`; runs bounded one-time manual handoff probe (without modifying `gain`) when `exposure is None` in software-AE mode; pauses `_run_ae` while `_glow_pending`; enforces `UVC_SETTLE_FRAMES = 3`; preserves `pvp_local` `controls_pending` accumulator reset; refunds `_reference_attempt.spent` by 1 ONLY when a planned `_ae` re-capture `adopted is True`.

- [ ] **Step 1: Write failing tests** (`test_auto_exposure.py`, `test_reference_frame.py`, `test_worker_safety.py`).
- [ ] **Step 2: Run tests to confirm RED**.
- [ ] **Step 3: Implement Task 2 across `auto_exposure.py`, `camera.py`, `worker_inprocess.py`, and `worker.py`**.
- [ ] **Step 4: Re-run `test_auto_exposure.py`, `test_reference_frame.py`, `test_local_confirmation_window.py`, `test_worker_safety.py` to confirm GREEN**.

---

### Task 3: Ambient-Decoupled LED Brightness Loop & Calibration Seeding

**Files:**
- Modify: `katrain/vision/led_geometry_calibrator.py:557-588, 770-855`
- Modify: `katrain/web/core/geometry_calibration_service.py`
- Modify: `katrain/vision/worker_inprocess.py:1259-1315, 3296-3314`
- Modify: `katrain/web/server.py:1143-1160, 5240-5430`
- Test: `tests/web_ui/test_led_brightness_loop.py`, `tests/test_vision/test_led_glow.py`, `tests/test_geometry_calibration_service.py`

**Interfaces:**
- Record `"score": result.score` in BOTH `_locate_anchor` and `FivePointLedGeometryCalibrator._locate_batch`; call `probe_frame_exposure` before `_locate_batch` flashes all 5 LEDs.
- Calibration seed score filters `[a for a in result.attempts if a.get("ok") and float(a.get("score") or 0) > 0]`; invoke optional `on_guidance_seeded(score, scale)`.
- `worker_inprocess`: steady placement cells vs blinking removal cells do not cancel each other's `_glow_pending`; skip measurement when `_last_raw is None`; emit `"ambient_proxy"` and `"exposure"` in `led_glow`.
- `server.py`: `DAYLIGHT_SAFE_START_SCALE = 0.75`, `GUIDANCE_STATE_MAX_AGE_S = 1800.0`, `DAYLIGHT_AMBIENT_THRESHOLD = 220.0`, preserving `guidance.json` exact JSON keys and `UNRECOGNISABLE_GLOW = 60_000.0` nighttime cap; jump/floor on daylight only when `ambient_proxy >= DAYLIGHT_AMBIENT_THRESHOLD`.

- [ ] **Step 1: Write failing tests**.
- [ ] **Step 2: Run tests to confirm RED**.
- [ ] **Step 3: Implement Task 3 cleanly**.
- [ ] **Step 4: Run pytest across `test_led_brightness_loop.py`, `test_led_glow.py`, `test_geometry_calibration_service.py` to confirm GREEN**.

---

### Task 4: Hardware-ACKed `/api/v1/led/guidance`, `baipu_session_watch.py` Sync & `20-vision-led.conf`

**Files:**
- Modify: `katrain/web/core/led_service.py:327-345, 719-773, 1123-1158`
- Modify: `katrain/web/api/v1/endpoints/led.py:86-89`
- Modify: `/Users/fan/Repositories/smartbox-software/provisioning/systemd/smartbox-katrain.service.d/20-vision-led.conf:18`
- Modify: `/Users/fan/.katrain/tools/baipu_session_watch.py:271-485`
- Test: `tests/test_led_service.py`, `tests/test_led_api.py`, plus simulation test for `baipu_session_watch.py`

**Interfaces:**
- `LedService.guidance_state()` updated atomically inside `_finish()` under `_usb_lock` across all display mutators (`set_points`, `clear`, `set_rgb_points`) and cleared on `begin_usb_recovery()`/disconnect; `GET /api/v1/led/guidance` returns `guidance_state()`; `GET /api/v1/led/status` unchanged.
- `baipu_session_watch.py`: `/api/v1/led/guidance` polling thread active ONLY between `start_capture` and `stop_capture`; matches expected `(row, col)` + `shown_revision > last_capture_shown_revision`; full-res ROI `dark_board` & `led_visible` with area-scaled thresholds (`~200` / `>= 12` per `25×25` patch).

- [ ] **Step 1: Write failing tests**.
- [ ] **Step 2: Run tests to confirm RED**.
- [ ] **Step 3: Implement Task 4 across `led_service.py`, `led.py`, `20-vision-led.conf`, and `baipu_session_watch.py`**.
- [ ] **Step 4: Run pytest + simulation test to confirm GREEN**.

---

### Task 5: Full Verification, Independent Pro Adversarial Code Review, 4-Step Release & Live RK3562 Verification

- [ ] **Step 1:** Run full affected pytest suites + `black -l 120 --check katrain tests`.
- [ ] **Step 2:** Independent Pro adversarial code review across full diff (`katrain-kiosk-debug`, `smartbox-software`, `baipu_session_watch.py`); resolve any findings and re-run tests.
- [ ] **Step 3:** Execute 4-step integration & deploy workflow (`fix/kiosk-ui-debug` -> `develop` -> `smartbox-software` submodule + `20-vision-led.conf` -> `home-ubuntu`, `ucloud-v100`, `rk3562-v2-local`).
- [ ] **Step 4:** Live hardware verification on `rk3562-v2-local` (idle == no AE/UVC poking; active == `exposure_auto=1`, `[2, 1250]`, zero FPS drop, zero `board_lost` churn) & restart `task-2479` watcher.
