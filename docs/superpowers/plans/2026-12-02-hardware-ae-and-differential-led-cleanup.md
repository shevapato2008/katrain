# Hardware AE & Differential LED Brightness Cleanup Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Remove unused runtime software auto-exposure (`ExposureController`, V4L2 probe, `gain` replay, `compute_ambient_proxy`, `in_daylight`) and switch RK3562/KaTrain to hardware AE (`--vision-auto-exposure hardware`) paired with pure lit-minus-dark differential LED brightness control without polling or reboot regressions.

**Architecture:** Hardware UVC AE (`exposure_auto=3`) manages camera sensor exposure and AGC natively, keeping indoor/evening board luminance high (~155–165 median) without starving weak light. LED guidance brightness in [server.py](file:///Users/fan/Repositories/katrain-kiosk-debug/katrain/web/server.py) consumes the single `led_glow` lit-minus-dark reading emitted per newly lit bare lamp, using normal squared-ratio convergence, specular glare lift, startup/runtime 30-minute staleness recovery, and consecutive distinct-cell `low_signal`/`no_blob` boost to `0.75` — completely independent of exposure readbacks and preserving `CameraHub` lockless `grab_fresh`, `/api/v1/led/guidance`, and calibration seeding.

**Tech Stack:** Python 3.11+, FastAPI, OpenCV UVC/V4L2, NumPy, pytest, Black (`-l 120`), systemd drop-in (`20-vision-led.conf`).

**Spec:** User direction (2026-12-02 19:17–19:38 CST): remove software AE & dual-stream ambient-proxy machinery, rely exclusively on hardware AE + per-lamp differential LED visibility checks without polling, clean all dead code/tests, review with high-tier models, and deploy via the 4-step workflow.

---

## Global Constraints

1. **Preserve Hardware AE Night & Indoor Image Quality & Submodule Compatibility:** `VisionServiceConfig.auto_exposure` defaults to `"hardware"`, `provisioning/systemd/smartbox-katrain.service.d/20-vision-led.conf` passes `--vision-auto-exposure hardware` (removing `--vision-ae-target`), and legacy callers passing `--vision-auto-exposure software`, `--vision-ae-target ...`, or `VisionServiceConfig(ae_target=...)` (specifically `smartbox-software/gomoku/api/gomoku_api/vision/hardware.py`) must remain compatible (deprecated no-op / `"software"` coerced to `"hardware"` with warning) rather than crashing at startup.
2. **Preserve Nighttime White-Stone Safety Ceiling:** `LED_GLOW_TARGET = 35_000.0`, `LED_GLOW_DEADBAND = (0.8, 1.25)`, `LED_GLOW_RELATCH = (0.5, 2.0)`, `LED_GLOW_STEP = (0.5, 2.0)`, `LED_GLARE_MAX_GLOW = 50_000.0`, `DAYLIGHT_SAFE_START_SCALE = 0.75`, and `GUIDANCE_STATE_MAX_AGE_S = 1800.0` remain intact. Nighttime/occluded/glare/disconnected failures must never ratchet nighttime LED brightness above what white stones survive (`UNRECOGNISABLE_GLOW = 60_000.0`).
3. **Zero Polling & Zero Inference Tax:** No background polling loop is added for LED visibility; LED adjustments happen strictly inside `_adjust_led_brightness` when a `led_glow` event arrives from `_measure_pending_glow`.
4. **Preserve Non-AE Improvements from `eaf49c654`:**
   - Keep `CameraHub` lockless `grab_fresh`, `_active_grabs`, `_drain_active_grabs_locked`, and USB recovery abort wakeup (`tests/test_camera_hub.py`).
   - Keep `LedService.guidance_state()` and `GET /api/v1/led/guidance` (`tests/test_led_api.py`, `tests/test_led_service.py`).
   - Keep `LedGeometryCalibrator` `score` logging, pre-batch exposure probe, and `on_guidance_seeded` (`tests/test_geometry_calibration_service.py`, `tests/test_led_geometry_calibrator.py`).
   - Keep steady vs blinking `_glow_pending` separation and `_last_raw is None` guard in `worker_inprocess.py` (`tests/test_vision/test_led_glow.py`).
   - Keep exact 3-key `guidance.json` schema (`{"guidance_scale", "settled", "settled_score"}`).
5. **Preserve Unrelated Repo Files:** Never touch `katrain/web/ui/src/kiosk/__tests__/fixtures/engine_game_state.json`, `docs/superpowers/plans/2026-11-30-*.md`, `smartbox-nuitka-toolchain:arm64`, or `feat/golden-image-automation-20261102`.

## Review Focus

1. **Nighttime White-Stone & Disconnect Guards:** Two consecutive failures at the *same* `(row, col)` (e.g., player's hand hovering over one cell twice), missing `(row, col)` (`None`), `ambiguous_blobs` (`score > 0`), `glare`, `area > LED_GLOW_MAX_AREA`, disconnected transport (`led.is_connected() is False`), disconnected Board A (`led.is_board_connected() is False`), or `before >= 0.75` must NEVER boost to `0.75`. Only 2 consecutive `low_signal`/`no_blob` (`score <= 0`) failures at **distinct valid `(row, col)` coordinates** while `before < 0.75` and both LED transport and Board A are connected trigger `dim-unusable-boost` (while duplicate `(row, col)` leaves `led_consecutive_unusable` unchanged rather than resetting to `0`, and `glare and settled` resets `led_last_unusable_coord = None`).
2. **Stale Session Recovery Without Process Restart:** `_load_guidance_scale` initializes `app.state.led_glow_last_active_at = None`, sets `= path.stat().st_mtime` when `guidance.json` is valid and NOT expired (`age_s <= 1800` or `scale >= 0.75`), and sets `= None` if expired (`scale` already reset to `0.75`) or corrupt/missing. During runtime (`now - led_glow_last_active_at > 1800.0` and `before < 0.75`): a dim usable lamp unlocks (`effective_settled = False`) so normal `ratio**0.5` converges immediately, while a missed non-glare `dim_miss` lamp boosts on lamp #1 (`stale-dim-boost`). At `led_consecutive_unusable == 1` (no boost yet), do NOT refresh `led_glow_last_active_at`. When resetting `led_glow_settled_score = 0.0` on boost, mutate it only inside `if changed or now_settled != settled:`.
3. **Diagnostic `bright=` Log & Calibration Manual->Auto Handoff:** Removing `self._ae` from `worker.py` and `worker_inprocess.py` must keep `_brightness_log()` working via passive `self._last_bstats = meter_brightness(warped)` on active motion-stable frames and preserve `GeometryCalibrationService(restore_auto_exposure_on_success=runtime_hardware_ae)` so calibration temporarily locks manual exposure and restores `CAMERA_AUTO_EXPOSURE_ON` on success.
4. **Dead Code & Unused Import Zero-Remainder Sweep:** After Tasks 1–3 merge, searching `katrain/` and `tests/` for `compute_ambient_proxy`, `ExposureController`, `DAYLIGHT_AMBIENT_THRESHOLD`, `max_cell_clip_frac`, `glare_hold_evals`, `_ae_probe`, `_ae_settle`, `_planned_ae_ref_generation`, `explicit_exposure`, `led_daylight_dimmed`, and `ambient_proxy` must return zero matches, and removed unused imports/locals (`CAMERA_AUTO_EXPOSURE_MANUAL`, tail `FrameMetadata` in `worker_inprocess.py`, unused `sys`, dead `active_expected_color`, `tr.mark("ae")`) must be clean.
5. **`FrameMetadata` Positional Backward Compatibility:** Removing `exposure, auto_exposure, gain` from `FrameMetadata` leaves all existing 8- or 9-arg callers across `tests/test_camera_hub.py`, `tests/test_vision/test_reference_frame.py`, `tests/test_physical_move_safety_acceptance.py`, and `tests/test_vision/test_local_confirmation_window.py` intact, and removes/updates all tests constructed during `eaf49c654`.

---

## File Map (3 Strictly Disjoint Ownership Slices for Isolated Parallel Execution)

Parallel implementers MUST run in isolated `Workspace="share"` worktrees (so Task 1 deleting `ExposureController` does not break Task 2's intermediate test import before all 3 patches merge back cleanly into `fix/kiosk-ui-debug`):

- **Task 1 (Core Exposure, Camera & Config Cleanup):**
  - Modify: `katrain/vision/auto_exposure.py:1-233`
  - Modify: `katrain/vision/camera.py:123-138, 200-445, 650-955`
  - Modify: `katrain/web/core/camera_hub.py:429-469`
  - Modify: `katrain/vision/config_service.py:1-65, 117-185`
  - Test: `tests/test_vision/test_auto_exposure.py`, `tests/test_vision/test_config_service.py`, `tests/test_camera_hub.py`
- **Task 2 (Vision Worker Cleanup):**
  - Modify: `katrain/vision/worker_inprocess.py` (`_ae*`, `_last_camera_metadata`, `_planned_ae_ref_generation`, `_measure_pending_glow`, `_brightness_log`, `_loop`, unused imports/vars)
  - Modify: `katrain/vision/worker.py` (`_ae*`, `_brightness_log`, `_run_ae`, `_processing_loop`, unused imports)
  - Test: `tests/test_vision/test_worker_commands.py`, `tests/test_vision/test_worker_safety.py`, `tests/test_vision/test_reference_frame.py`, `tests/test_vision/test_led_glow.py`
- **Task 3 (Exposure-Free Differential LED Brightness Loop & Systemd Default):**
  - Modify: `katrain/web/server.py:920-946, 988-992, 1132-1137, 5270-5488, 6798-7010`
  - Modify: `/Users/fan/Repositories/smartbox-software/provisioning/systemd/smartbox-katrain.service.d/20-vision-led.conf`
  - Test: `tests/web_ui/test_led_brightness_loop.py`

---

### Task 1: Core Exposure, Camera & Config Cleanup

**Files:**
- Modify: `katrain/vision/auto_exposure.py:1-233`
- Modify: `katrain/vision/camera.py:123-138, 208-218, 245-253, 338-376, 383-426, 654-695, 752-791, 845-955`
- Modify: `katrain/web/core/camera_hub.py:429-469`
- Modify: `katrain/vision/config_service.py:1-65, 117-126, 157-185`
- Test: `tests/test_vision/test_auto_exposure.py`, `tests/test_vision/test_config_service.py`, `tests/test_camera_hub.py`

**Interfaces:**
- `katrain/vision/auto_exposure.py`:
  - `BrightnessStats(median: float, clip_frac: float, shadow_frac: float)` (no `max_cell_clip_frac`)
  - `meter_brightness(warped: np.ndarray, margin_cells: float = 1.0, grid_size: int = 19) -> BrightnessStats`
  - Removed: `compute_ambient_proxy`, `ExposureController`
- `katrain/vision/camera.py`:
  - `FrameMetadata(stream_generation, frame_seq, camera_read_monotonic, controls_requested_generation, controls_applied_generation, controls_effective, controls_completed_at, ownership_known, advisory=False)`
  - `CameraManager.request_controls(self, exposure: float | None = None, auto_exposure: float | None = None) -> None`
  - Removed: `_desired_gain`, `_explicit_auto_exposure`, `_explicit_exposure`, `_explicit_gain`, `explicit_exposure` property, V4L2 gain write/readback
- `katrain/web/core/camera_hub.py`:
  - `CameraHub.request_controls(self, exposure: float | None = None, auto_exposure: float | None = None) -> None`
  - Removed: `gain` param, `explicit_exposure` property
- `katrain/vision/config_service.py`:
  - `VisionServiceConfig.auto_exposure: str = "hardware"`
  - `VisionServiceConfig.ae_target: str | None = None` (deprecated no-op kept solely for cross-repo callers like `smartbox-software/gomoku/api/gomoku_api/vision/hardware.py`; not parsed/validated and omitted from `to_worker_config()`)
  - `VisionServiceConfig.to_worker_config() -> dict` contains `"auto_exposure": self.auto_exposure` (no `"ae_target_lo"`, `"ae_target_hi"`)
  - Removed: `AE_SCALAR_HALF_WIDTH`, `_AE_TARGET_ACCEPTED_FORMS`, `_invalid_ae_target_error`, `parse_ae_target`

- [ ] **Step 1: Update tests to assert cleaned hardware-AE contracts (failing tests first)**

Update `tests/test_vision/test_config_service.py`:
```python
import katrain.vision.config_service as config_service
from katrain.vision.config_service import VisionServiceConfig


class TestVisionServiceConfigDefaults:
    def test_default_auto_exposure_is_hardware(self):
        cfg = VisionServiceConfig()
        assert cfg.auto_exposure == "hardware"
        worker_cfg = cfg.to_worker_config()
        assert worker_cfg["auto_exposure"] == "hardware"
        assert "ae_target_lo" not in worker_cfg
        assert "ae_target_hi" not in worker_cfg
        assert not hasattr(config_service, "parse_ae_target")

    def test_deprecated_ae_target_kwarg_accepted_as_noop_and_off_forwards(self):
        cfg = VisionServiceConfig(auto_exposure="off", ae_target="145")
        worker_cfg = cfg.to_worker_config()
        assert worker_cfg["auto_exposure"] == "off"
        assert "ae_target_lo" not in worker_cfg
        assert "ae_target_hi" not in worker_cfg
```

Update `tests/test_vision/test_auto_exposure.py`:
- Remove `TestExposureController`, `stats()`, `controller()`, `test_meter_brightness_cell_glare_across_non_divisible_and_tiny_resolutions`, `test_exposure_controller_glare_hysteresis_and_post_quantize_clamp_1250`, `test_compute_ambient_proxy_rejects_stale_shadow_exposure_until_explicit_write`, and `test_frame_metadata_8_positional_args_backward_compatible_and_carries_explicit_exposure`, and remove `ExposureController` from the `katrain.vision.auto_exposure` import.
- Add:
  ```python
  def test_software_ae_symbols_removed_and_frame_metadata_8_positional_args():
      import katrain.vision.auto_exposure as ae_mod
      from katrain.vision.camera import CameraManager, FrameMetadata

      assert not hasattr(ae_mod, "ExposureController")
      assert not hasattr(ae_mod, "compute_ambient_proxy")
      assert not hasattr(BrightnessStats(median=128.0, clip_frac=0.0, shadow_frac=0.0), "max_cell_clip_frac")
      assert not hasattr(CameraManager, "explicit_exposure")
      meta = FrameMetadata(1, 2, 3.0, 4, 4, True, 2.5, False)
      assert (meta.stream_generation, meta.frame_seq, meta.advisory) == (1, 2, False)
      assert not hasattr(meta, "exposure")
      assert not hasattr(meta, "gain")
  ```
- Keep ALL 4 `TestMeterBrightness` tests and ALL 26 `TestCameraRuntimeControls` tests (32 parametrized cases) intact.
- Update `TestConfigPlumbing.test_worker_config_carries_ae_fields` to assert `VisionServiceConfig().to_worker_config()["auto_exposure"] == "hardware"` and `VisionServiceConfig(auto_exposure="off").to_worker_config()["auto_exposure"] == "off"`.

- [ ] **Step 2: Run Task 1 tests to confirm expected RED**

Run: `CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q tests/test_vision/test_auto_exposure.py tests/test_vision/test_config_service.py tests/test_camera_hub.py`
Expected: FAIL on assertions checking removed symbols and `"hardware"` default.

- [ ] **Step 3: Implement Task 1 removals cleanly**
1. Edit `katrain/vision/auto_exposure.py`: remove `compute_ambient_proxy`, `ExposureController`, and `max_cell_clip_frac`; keep `BrightnessStats(median, clip_frac, shadow_frac)` and `meter_brightness`; rewrite module docstring to document board-ROI brightness metering for hardware-AE stabilization and diagnostics.
2. Edit `katrain/vision/camera.py`: remove `exposure`/`auto_exposure`/`gain` fields on `FrameMetadata`; remove `_desired_gain`, `_explicit_auto_exposure`, `_explicit_exposure`, `_explicit_gain`, `explicit_exposure` property, and V4L2 gain write/readback/replay logic across `__init__`, `_open_locked`, `_read_frames`, `request_controls`, `_apply_pending_controls`, while keeping `_desired_auto_exposure`, `_desired_exposure`, `controls_generation`, `_converge_hardware_ae_then_lock`, and `_grab_abort` untouched.
3. Edit `katrain/web/core/camera_hub.py`: revert `request_controls(self, exposure=None, auto_exposure=None)` and remove `explicit_exposure`; update comment above `request_controls`.
4. Edit `katrain/vision/config_service.py`: remove `parse_ae_target`, `AE_SCALAR_HALF_WIDTH`, `_AE_TARGET_ACCEPTED_FORMS`, `_invalid_ae_target_error`; set `auto_exposure: str = "hardware"`; keep `ae_target: str | None = None` as a deprecated no-op field; strip `ae_target_lo`/`ae_target_hi` from `to_worker_config()`; remove unused `math` import if unused.

- [ ] **Step 4: Format and verify Task 1 tests PASS**

Run:
```bash
/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/black -l 120 katrain/vision/auto_exposure.py katrain/vision/camera.py katrain/web/core/camera_hub.py katrain/vision/config_service.py tests/test_vision/test_auto_exposure.py tests/test_vision/test_config_service.py
CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q tests/test_vision/test_auto_exposure.py tests/test_vision/test_config_service.py tests/test_camera_hub.py tests/test_capture_service.py
```
Expected: All PASS (0 failed).

---

### Task 2: Vision Worker Cleanup

**Files:**
- Modify: `katrain/vision/worker_inprocess.py:16, 25-35, 386-412, 1142-1153, 1315-1347, 1439-1591, 1944-1982, 2050-2114, 3095-3100`
- Modify: `katrain/vision/worker.py:20, 30-35, 148-165, 380-390, 992-1027`
- Test: `tests/test_vision/test_worker_commands.py`, `tests/test_vision/test_worker_safety.py`, `tests/test_vision/test_reference_frame.py`, `tests/test_vision/test_led_glow.py`

**Interfaces:**
- Produces cleanly in `InProcessAdapter` and `_VisionWorkerLoop`:
  - `self._last_bstats: BrightnessStats | None = None`, updated directly via `self._last_bstats = meter_brightness(warped)` whenever `found and warped is not None` inside active loops (and cleared on idle / `UNBIND`).
  - `_brightness_log(self) -> str` returns `"" if self._last_bstats is None else f"bright={self._last_bstats.median:.0f}(clip={self._last_bstats.clip_frac * 100:.1f}%)"`.
  - `_measure_pending_glow` emits `{"type": "led_glow", "data": {"row", "col", "lit_at", "ok", "score", "peak", "area", "reason", "clipped"}}` (no `"ambient_proxy"` or `"exposure"` keys).
  - Removed completely: `ExposureController`, `compute_ambient_proxy`, `CAMERA_AUTO_EXPOSURE_MANUAL`, `FrameMetadata` (in `worker_inprocess.py`), unused `import sys`, `_ae`, `_ae_advisory`, `_ae_settle_*`, `_ae_probe_*`, `_planned_ae_ref_generation`, `_last_camera_metadata`, `UVC_SETTLE_FRAMES`, `_begin_ae_settle`, `_tick_ae_settle`, `_run_ae`, dead `active_expected_color` at `_loop:2053`, `tr.mark("ae")` at `_loop:2102-2103`, and the `_planned_ae_ref_generation` refund branch in `_maybe_capture_reference`.

- [ ] **Step 1: Update worker & reference-frame & led_glow tests**

1. `tests/test_vision/test_worker_commands.py`:
   - Delete ALL 9 obsolete `worker._ae = None` / `w._ae = None` stubs at lines `725, 772, 833, 1050, 1237, 1393, 1455, 1771, 1860`.
   - Delete `_AE_DOC`, `_assert_ae_actuates_off_the_deciding_frame`, `_ae_probe`, `test_inprocess_ae_is_muted_only_on_the_frame_that_decides_a_confirmation`, `test_subprocess_ae_is_muted_only_on_the_frame_that_decides_a_confirmation` (lines 1256–1322).
   - Add `test_inprocess_and_subprocess_brightness_log_formats_without_software_ae` verifying `_brightness_log()` formats `bright=140(clip=0.0%)` from `_last_bstats` (without `_ae`) and returns `""` when `_last_bstats is None`.
2. `tests/test_vision/test_worker_safety.py`:
   - Replace `test_software_ae_and_probe_remain_completely_inactive_while_needs_frames_is_false` with `test_passive_metering_and_camera_remain_inactive_while_needs_frames_is_false` (using 8-arg `FrameMetadata`) verifying `needs_frames() is False` never reads camera frames and keeps `_last_bstats is None`, while `needs_frames() is True` updates `_last_bstats` without issuing any runtime `request_controls` calls.
   - Delete `test_external_3_to_1_handoff_resets_stale_exposure_and_reprobes` and `test_stub_camera_with_static_generations_does_not_reprobe_in_loop`.
   - Update `test_unbind_clears_last_raw_and_bstats_and_glow_pending` (using 8-arg `FrameMetadata` if needed only on local camera, or testing `_last_raw`, `_last_bstats`, `_glow_pending`, `not hasattr(w, "_last_camera_metadata")`, `not hasattr(w, "_ae")`).
3. `tests/test_vision/test_reference_frame.py`:
   - Delete `test_planned_ae_step_refunds_reference_attempt_only_on_adopted_recapture` (lines 1695–1742).
4. `tests/test_vision/test_led_glow.py`:
   - Replace `test_skipped_measurement_when_last_raw_is_none_and_carries_ambient_proxy` with `test_skipped_measurement_when_last_raw_is_none_and_omits_exposure_fields`, asserting `_last_raw is None` skips measurement and the next lit lamp emits `led_glow` without `"ambient_proxy"` or `"exposure"` keys.

- [ ] **Step 2: Run Task 2 tests to confirm RED**

Run: `CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q tests/test_vision/test_worker_commands.py tests/test_vision/test_worker_safety.py tests/test_vision/test_reference_frame.py tests/test_vision/test_led_glow.py`
Expected: FAIL on assertions expecting removed software-AE / `ambient_proxy` fields.

- [ ] **Step 3: Clean `worker_inprocess.py` and `worker.py`**
1. In `katrain/vision/worker_inprocess.py`:
   - Remove `ExposureController`, `compute_ambient_proxy`, `CAMERA_AUTO_EXPOSURE_MANUAL`, `FrameMetadata`, and unused `import sys` (keep `meter_brightness`, `CameraManager`).
   - In `__init__`: remove `_ae`, `_ae_advisory`, `_last_camera_metadata`, `_ae_settle_generation`, `_ae_settle_frames_remaining`, `_ae_probe_state`, `_ae_probe_exposure`, `_ae_probe_steps`, `_ae_probe_done_key`, `_planned_ae_ref_generation`. Keep `self._last_bstats = None`.
   - In `_maybe_capture_reference`: remove the `elif adopted and self._planned_ae_ref_generation...` refund branch.
   - In `_measure_pending_glow`: remove `meta`, `bstats`, `ambient_proxy`, and the `"ambient_proxy"`/`"exposure"` keys from the emitted `led_glow` dict.
   - Update `_brightness_log(self)`: return `"" if self._last_bstats is None else f"bright={self._last_bstats.median:.0f}(clip={self._last_bstats.clip_frac * 100:.1f}%)"`.
   - Delete `UVC_SETTLE_FRAMES`, `_begin_ae_settle`, `_tick_ae_settle`, `_run_ae`.
   - In `_loop`: remove `self._ae_settle_*`, `self._ae_probe_*`, `self._ae.reset_transient()`, `self._last_camera_metadata` assignments, dead `active_expected_color` at line 2053, `tr.mark("ae")` at lines 2102–2103, and `ae_settling` gate; set `self._last_bstats = meter_brightness(warped)` directly when `found and warped is not None`.
   - In `UNBIND`: remove `self._last_camera_metadata = None`.
2. In `katrain/vision/worker.py`:
   - Remove `ExposureController`, `CAMERA_AUTO_EXPOSURE_MANUAL`, and unused `import sys` (keep `meter_brightness`, `CameraManager`).
   - In `__init__`: remove `self._ae` and `self._ae_advisory`; keep `self._last_bstats = None`.
   - Update `_brightness_log(self)` identically to `InProcessAdapter._brightness_log()`.
   - Delete `_run_ae`.
   - In `_processing_loop`: replace `if self._ae is not None: self._run_ae(meter_brightness(warped))` with `self._last_bstats = meter_brightness(warped)`.

- [ ] **Step 4: Format and verify Task 2 tests PASS**

Run:
```bash
/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/black -l 120 katrain/vision/worker_inprocess.py katrain/vision/worker.py tests/test_vision/test_worker_commands.py tests/test_vision/test_worker_safety.py tests/test_vision/test_reference_frame.py tests/test_vision/test_led_glow.py
CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q tests/test_vision/test_worker_commands.py tests/test_vision/test_worker_safety.py tests/test_vision/test_reference_frame.py tests/test_vision/test_led_glow.py tests/test_vision/test_local_confirmation_window.py
```
Expected: All PASS (0 failed).

---

### Task 3: Exposure-Free Differential LED Brightness Loop & Systemd Default

**Files:**
- Modify: `katrain/web/server.py:920-946, 988-992, 1132-1137, 5270-5488, 6798-7010`
- Modify: `/Users/fan/Repositories/smartbox-software/provisioning/systemd/smartbox-katrain.service.d/20-vision-led.conf`
- Test: `tests/web_ui/test_led_brightness_loop.py`

**Interfaces:**
- Constants in `katrain/web/server.py`:
  - `LED_GLARE_BRIGHTEN_STEP = 1.25`, `LED_GLARE_MAX_GLOW = 50000.0`, `DAYLIGHT_SAFE_START_SCALE = 0.75`, `GUIDANCE_STATE_MAX_AGE_S = 1800.0` (removed: `DAYLIGHT_AMBIENT_THRESHOLD`).
- Helper & CLI parser in `katrain/web/server.py`:
  - `def _coerce_vision_auto_exposure(value: str | None, log) -> str | None:` returns `None` if `None`, logs deprecation warning and returns `"hardware"` if `"software"`, else returns `value`.
  - `def build_parser() -> argparse.ArgumentParser:` extracted from `run_web()`, keeping `default_host = settings.KATRAIN_HOST` and `default_port = settings.KATRAIN_PORT` evaluated *inside* `build_parser()` (not at module import time, preserving `monkeypatch.setattr` in `test_baipu_collect_startup_wiring`), keeping `--vision-auto-exposure` `default=None` (`choices=["hardware", "off", "software"]`, updated help), and keeping `--vision-ae-target` as deprecated no-op flag (`default=None`).
  - `run_web()` defines `log = logging.getLogger("katrain_web")`, calls `parser = build_parser()`, applies `coerced_ae = _coerce_vision_auto_exposure(args.vision_auto_exposure, log)`, sets `vision_kwargs["auto_exposure"] = coerced_ae` only when not `None`, and does NOT pass `ae_target` into `VisionServiceConfig`.
- LED state on `app.state`:
  - `led_glow_last_active_at: float | None` (initialized `None` in `_lifespan_board` before `_load_guidance_scale` and at the top of `_load_guidance_scale`; set to `path.stat().st_mtime` when `guidance.json` loads without staleness reset, `None` when stale-reset to `0.75`; set to `time.time()` in `seed_guidance_brightness` and in `_adjust_led_brightness` ONLY on glare lift, usable reading, or `stale-dim-boost` / `dim-unusable-boost`).
  - `led_consecutive_unusable: int`, `led_last_unusable_coord: tuple[int, int] | None` (removed: `led_daylight_dimmed`, `led_last_unusable_key`).
- `_adjust_led_brightness(app: FastAPI, data: dict, log) -> None`:
  1. Connection check compatible with test fakes and Board A detection:
     ```python
     transport_ok = bool(led.is_connected()) if callable(getattr(led, "is_connected", None)) else True
     board_ok = (led.is_board_connected() is not False) if callable(getattr(led, "is_board_connected", None)) else True
     led_connected = transport_ok and board_ok
     ```
  2. `now = time.time()`, `last_active = getattr(app.state, "led_glow_last_active_at", None)`, `is_stale_gap = last_active is not None and (now - float(last_active)) > GUIDANCE_STATE_MAX_AGE_S`.
  3. `row_val, col_val = data.get("row"), data.get("col")`; `valid_coord = row_val is not None and col_val is not None`; `coord = (int(row_val), int(col_val)) if valid_coord else None`.
  4. `dim_miss = (not usable) and (not glare) and score <= 0 and str(data.get("reason") or "") in {"low_signal", "no_blob"} and int(data.get("area") or 0) <= LED_GLOW_MAX_AREA and valid_coord and led_connected`.
  5. `if glare and settled:`: existing glare lift & unlatch, reset `app.state.led_consecutive_unusable = 0` AND `app.state.led_last_unusable_coord = None`, set `app.state.led_glow_last_active_at = now`.
  6. `elif not usable:`:
     - If `dim_miss and before < DAYLIGHT_SAFE_START_SCALE`:
       - If `is_stale_gap`: boost immediately on lamp #1 -> `after = DAYLIGHT_SAFE_START_SCALE`, `now_settled = False`, `why = "stale-dim-boost"`, reset counter & `led_last_unusable_coord = None`, set `app.state.led_glow_last_active_at = now`.
       - Else:
         - If `coord != getattr(app.state, "led_last_unusable_coord", None)`:
           `app.state.led_last_unusable_coord = coord`
           `app.state.led_consecutive_unusable = int(getattr(app.state, "led_consecutive_unusable", 0)) + 1`
         - (Duplicate `coord` leaves `led_consecutive_unusable` unchanged; does NOT increment and does NOT reset.)
         - If `int(getattr(app.state, "led_consecutive_unusable", 0)) >= 2`:
           `after = DAYLIGHT_SAFE_START_SCALE`, `now_settled = False`, `why = "dim-unusable-boost"`, reset `led_consecutive_unusable = 0` and `led_last_unusable_coord = None`, set `app.state.led_glow_last_active_at = now`.
         - Else: `why = "unusable"` (do NOT update `led_glow_last_active_at` yet).
     - Else: reset `app.state.led_consecutive_unusable = 0` and `app.state.led_last_unusable_coord = None`, `why = "glare-unsettled" if glare else "unusable"`.
  7. `else:` (`usable`):
     - Reset `app.state.led_consecutive_unusable = 0`, `app.state.led_last_unusable_coord = None`, set `app.state.led_glow_last_active_at = now`.
     - `effective_settled = False if (is_stale_gap and before < DAYLIGHT_SAFE_START_SCALE) else settled`.
     - Compute relatch / deadband / `ratio**0.5` step against `effective_settled`.
  8. Persistence & state update: inside `if changed or now_settled != settled:`, update `app.state.led_glow_settled = now_settled`, set `app.state.led_glow_settled_score = score` when `now_settled` OR `app.state.led_glow_settled_score = 0.0` when `after > before and not now_settled` (`glare`, `stale-dim-boost`, `dim-unusable-boost`), then `_save_guidance_scale(...)`.

- [ ] **Step 1: Replace daylight-ambient-proxy tests in `tests/web_ui/test_led_brightness_loop.py` with exposure-free differential brightness tests (failing first)**

Replace lines 359–513 in `tests/web_ui/test_led_brightness_loop.py` with tests verifying:
1. `test_consecutive_distinct_dim_failures_lift_scale_without_exposure_metadata`:
   - Same `(row, col)` repeated 4x never boosts `0.25 -> 0.75`.
   - `ambiguous_blobs` (`score > 0`), `glare`, `area > LED_GLOW_MAX_AREA`, missing coord (`row=None`), `is_connected=lambda: False`, `is_board_connected=lambda: False`, and `before >= 0.75` never boost.
   - Two consecutive `low_signal`/`no_blob` failures at distinct valid `(row, col)` coordinates while connected and `before < 0.75` boost to `DAYLIGHT_SAFE_START_SCALE (0.75)`, unlock (`settled=False`), clear `settled_score=0.0`, and call `set_guidance_scale(0.75)`.
   - `glare and settled` resets `led_last_unusable_coord = None` so a prior failed coord can still count later.
2. `test_runtime_stale_gap_unlocks_usable_reading_and_boosts_first_dim_miss(tmp_path)`:
   - Non-expired `guidance.json` preserves `path.stat().st_mtime` in `led_glow_last_active_at` (not overwritten with `time.time()`); expired `guidance.json` clears `led_glow_last_active_at` to `None`.
   - Runtime gap `> 1800s` at `0.15`: nighttime `score = LED_GLOW_TARGET` stays `0.15` & `settled=True`; dim `score = 0.55 * LED_GLOW_TARGET` unlocks & steps up; `low_signal` boosts on lamp #1 (`0.20 -> 0.75`).
3. `test_dimmed_brightness_steps_smoothly_upward_without_bouncing_to_floor`:
   - `0.75 -> 0.375`, then `0.5 * LED_GLOW_TARGET` steps to `0.375 * sqrt(2) < 0.75`.
4. `test_deprecated_software_ae_cli_flag_coerces_to_hardware_and_ae_target_is_noop`:
   - Tests `server.build_parser()` default `None` + `_coerce_vision_auto_exposure` coercing `"software" -> "hardware"` and accepting `--vision-ae-target 145`, AND drives `server.run_web()` end-to-end (stubbing `build_frontend`/`create_app`/`uvicorn.run` cleanly with `monkeypatch`) with `["--vision-model", "m.onnx", "--vision-auto-exposure", "software", "--vision-ae-target", "145"]` asserting `settings._vision_config.auto_exposure == "hardware"` (preserving `settings._vision_config` restore in cleanup/monkeypatch).
   *(Note: `test_board_lifespan_camera_degraded.py::test_baipu_collect_startup_wiring` is run in the combined post-merge gate with Task 1's `config_service.py`.)*

- [ ] **Step 2: Run Task 3 tests to confirm RED**

Run: `CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q tests/web_ui/test_led_brightness_loop.py`
Expected: FAIL on new assertions.

- [ ] **Step 3: Implement Task 3 changes in `katrain/web/server.py` and `20-vision-led.conf`**
1. Extract `build_parser()` (keeping `default_host`/`default_port` evaluated inside `build_parser()`) and `_coerce_vision_auto_exposure()` in `katrain/web/server.py`; in `run_web()`, initialize `log = logging.getLogger("katrain_web")` and pass `log` without passing `ae_target`.
2. Update `_load_guidance_scale`, `_lifespan_board` init (`led_glow_last_active_at = None`), `seed_guidance_brightness`, and `_adjust_led_brightness` in `katrain/web/server.py` per the exact specification above (removing `DAYLIGHT_AMBIENT_THRESHOLD`, `led_daylight_dimmed`, `led_last_unusable_key`).
3. Edit `/Users/fan/Repositories/smartbox-software/provisioning/systemd/smartbox-katrain.service.d/20-vision-led.conf` line 18: replace `--vision-auto-exposure software --vision-ae-target 145` with `--vision-auto-exposure hardware`.

- [ ] **Step 4: Format and verify Task 3 tests PASS**

Run:
```bash
/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/black -l 120 katrain/web/server.py tests/web_ui/test_led_brightness_loop.py
CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q tests/web_ui/test_led_brightness_loop.py tests/web_ui/test_board_lifespan_camera_degraded.py
/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q /Users/fan/Repositories/smartbox-software/provisioning/tests/test_vision_led_provisioning.py
```
Expected: Task 3 unit tests PASS (full `config_service` + `run_web` cross-check runs in Task 4 post-merge).

---

### Task 4: Post-Merge Integration, Cross-Repo & Zero-Remainder Verification

- [ ] **Step 1: Merge all 3 `Workspace="share"` patches cleanly onto `/Users/fan/Repositories/katrain-kiosk-debug` (`fix/kiosk-ui-debug`) and format-check**

```bash
/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/black --check -l 120 \
  katrain/vision/auto_exposure.py katrain/vision/camera.py katrain/web/core/camera_hub.py \
  katrain/vision/config_service.py katrain/vision/worker_inprocess.py katrain/vision/worker.py \
  katrain/web/server.py tests/test_vision/test_auto_exposure.py tests/test_vision/test_config_service.py \
  tests/test_vision/test_worker_commands.py tests/test_vision/test_worker_safety.py \
  tests/test_vision/test_reference_frame.py tests/test_vision/test_led_glow.py \
  tests/web_ui/test_led_brightness_loop.py
```

- [ ] **Step 2: Run full non-GPU suite & cross-repo compatibility suites**

```bash
CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q \
  tests/test_vision/ \
  tests/web_ui/test_led_brightness_loop.py \
  tests/web_ui/test_board_lifespan_camera_degraded.py \
  tests/web_ui/test_admin_vision_diagnostics.py \
  tests/test_camera_hub.py \
  tests/test_capture_service.py \
  tests/test_geometry_api.py \
  tests/test_geometry_calibration_service.py \
  tests/test_led_api.py \
  tests/test_led_service.py \
  tests/test_led_geometry_calibrator.py \
  tests/test_baipu_api.py \
  tests/test_physical_move_safety_acceptance.py

CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q

PYTHONPATH=/Users/fan/Repositories/katrain-kiosk-debug \
  /Users/fan/Repositories/smartbox-software/gomoku/api/.venv/bin/pytest -q \
  /Users/fan/Repositories/smartbox-software/gomoku/api/tests/test_vision_hardware.py \
  /Users/fan/Repositories/smartbox-software/gomoku/api/tests/test_vision_runner.py \
  /Users/fan/Repositories/smartbox-software/gomoku/api/tests/test_input_mode.py

/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q \
  /Users/fan/Repositories/smartbox-software/provisioning/tests/test_vision_led_provisioning.py
```

- [ ] **Step 3: Zero-remainder dead-code sweep across `katrain/` and `tests/`**

```bash
rg -n "compute_ambient_proxy|ExposureController|DAYLIGHT_AMBIENT_THRESHOLD|max_cell_clip_frac|glare_hold_evals|_ae_probe|_ae_settle|_planned_ae_ref_generation|explicit_exposure|led_daylight_dimmed|ambient_proxy|UVC_SETTLE_FRAMES" katrain/ tests/
```
Expected: zero matches (exit code `1`).
