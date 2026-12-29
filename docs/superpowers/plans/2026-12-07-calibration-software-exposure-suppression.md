# Calibration-Only Strong-Light Software Exposure Suppression Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add calibration-only downward software exposure suppression (`exposure_auto=1.0`, explicit descending `exposure_absolute`) to recover from strong-light / localized white-board glare overexposure when hardware AE (`exposure_auto=3.0`) leaves calibration blocked at the exposure gate or grid-lighting check.

**Architecture:** Introduce a pure, camera-free state machine [exposure_suppression.py](file:///Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-calib-exposure-suppression/katrain/vision/exposure_suppression.py) that classifies whole-frame and board-ROI brightness metrics and walks a hardware-grounded 5-step downward V4L2 `exposure_absolute` ladder with bounded binary midpoint refinement and best-hard-valid selection. Wire [geometry_calibration_service.py](file:///Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-calib-exposure-suppression/katrain/web/core/geometry_calibration_service.py) across `_converge_exposure`, `_wait_stable`, `_wait_lighting`, and `_run` so strong light is suppressed downward safely into manual mode (`1.0`), `_suppressed_exposure` is preserved across Pass-2 `_converge_exposure(quad=...)` without triggering `CameraManager(lock_exposure=True)`'s AE relock, unrecoverable control failures raise loudly rather than flashing with broken controls, and runtime gameplay / dark scenes / Gomoku contracts remain untouched.

**Tech Stack:** Python 3.11+, OpenCV V4L2 (`CAMERA_AUTO_EXPOSURE_MANUAL = 1.0`, `CAMERA_AUTO_EXPOSURE_ON = 3.0`), NumPy, pytest, Black (`-l 120`).

**Spec:** User direction (2026-12-07 12:16–12:27 CST) + empirical RK3562 UVC hardware constraints (`docs/known-issue-overexposure.md`, `katrain/vision/camera.py`, `katrain/web/core/geometry_calibration_service.py`):
1. Implement **only** software exposure suppression to mitigate strong light during calibration (**explicitly NO historical-mask fallback** in `CalibrationStabilityGate`).
2. Follow traditional superpowers workflow: formal plan -> independent adversarial plan review -> TDD implementation -> independent pro code review.
3. Preserve runtime hardware AE (`--vision-auto-exposure hardware`) and active live Baipu capture (`kifu_179383`) on RK3562 until post-review user-approved deployment.

---

## Global Constraints

1. **Calibration-Only Scope (No Historical-Mask Fallback, No Runtime Software AE):**
   - `CalibrationStabilityGate` (`katrain/vision/calibration_stability.py`), `auto_exposure.py`, `camera.py`, `camera_hub.py`, `capture_service.py`, `worker_inprocess.py`, `worker.py`, and `server.py` MUST NOT be modified.
   - Runtime recognition MUST keep `--vision-auto-exposure hardware` untouched, and `GeometryCalibrationService(restore_auto_exposure_on_success=True)` MUST still restore `CAMERA_AUTO_EXPOSURE_ON` (`3.0`) in `finally` on committed success (verified at `camera.py:836`: restoring `CAMERA_AUTO_EXPOSURE_ON` clears `CameraManager._desired_exposure = None`).
2. **Strict Downward-Only Actuation (Never Dark-Pushing or Stale Readback Replay):**
   - RK3562 HBV UVC driver empirical constraints (`camera.py:280-283`, `geometry_calibration_service.py:96,563,750`): increasing `exposure_absolute` fails to brighten dark frames (`exposure_auto_priority=0` clamps integration within frame period), `CAP_PROP_EXPOSURE` readbacks can report stale shadow values (`166` or `5000`), and lowering `exposure_absolute` (`min=2`, `100 = 10ms` 50Hz half-cycle) reliably suppresses highlights.
   - Never trigger `_suppress_overexposure` when a frame is dark/underexposed (`needs_suppression` is False), never read back `current_exposure` for replay, and keep `persist_state(..., CAMERA_STRATEGY_HARDWARE_AUTO_THEN_LOCK, ...)` unchanged.
3. **Preserve Existing Log Contracts, Grab Budgets, `CameraManager(lock_exposure=True)` Semantics & Cross-Repo Contracts:**
   - Do NOT alter the exact handover log template in `_converge_exposure`: `"geometry exposure converge: median %s -> manual, median now %s (in_band=%s steps=%d/%d outcome=%s capped=%s)"`. Suppression/keep-suppressed logging MUST NOT contain `"-> manual, median now"` or `"converge: start"`.
   - `SUPPRESSION_LADDER` uses 5 steps `(100.0, 50.0, 20.0, 8.0, 2.0)` with strictly 1 `grab_fresh` per ladder step when `controls_effective` resolves on grab #1 and 0 re-apply grabs when `best_exposure is None` and the scene remained `"over"` on the last probe. On `FakeAutoExposureCapture(converges=False, initial_level=254)`, total `grab_calls` in `test_exposure_convergence_is_bounded_when_the_camera_never_comes_back` is `1 + 20 + 1 + 5 + 1 = 28 <= 30` (including the final `_restore_exposure_controls` grab in `_run()` `finally`).
   - When `self._suppressed_exposure` is active during `_run()`, Pass-2 `_converge_exposure(quad=gate.quad)` MUST NOT call `_lock_preconverged_exposure(request)` (`request(auto_exposure=1.0)` without `exposure`), because on `CameraManager(lock_exposure=True, exposure=None)` (`camera.py:776-784`) that sets `hardware_lock_request = True`, re-enables `CAMERA_AUTO_EXPOSURE_ON (3.0)`, and wipes out `_desired_exposure`. Instead it verifies manual mode (`_verify_manual_exposure_lock()` / explicit `(1.0, self._suppressed_exposure)` or `_suppress_overexposure`).
   - Update `RestoringFakeCapture.grab_fresh` (`tests/test_geometry_calibration_service.py:1754`) so that once hardware AE has converged `current_exposure` to `140.0`, returning to `CAMERA_AUTO_EXPOSURE_OFF` preserves `level = 150` (matching `FakeAutoExposureCapture` at `L1690` and real V4L2 handover retention assumed by `test_success_keeps_new_manual_exposure` at `L1823-1845` and its 4 sibling tests `2151`, `2196`, `2362`, `2432`).
   - Omit `after_ts` when `after_ts is None` when calling `grab` (preserving compatibility with `FreshFakeCapture(settle_ms=0.0)`, `_CameraDropsOnFourthGrab`, `_StalledCamera`), never pass `timeout=` inside exposure metering/suppression, and always guard `mode is not None` before calling `_auto_exposure_readback_matches` (since `np.isfinite(None)` raises `TypeError`).
   - Preserve `smartbox-software/gomoku/api/tests/test_vision_katrain_contract.py` and `test_vision_hardware.py`.
4. **Control-Verification, Stale-Frame, & Cancellation Safety:**
   - Never continue calibration or enter LED flashing with broken camera controls (`controls_effective != True` or `auto_exposure != 1.0`): if `_recover_clean_manual_controls` or Branch-1 verification fails to establish verified manual mode, clear `self._suppressed_exposure = None` and raise `RuntimeError("manual exposure lock readback failed")`.
   - Never claim `succeeded=True` when `metrics is None`, `not hard_gates_pass(metrics)`, or `verified_ok` is False.
   - Track `self._stability_last_ts` / `cutoff = max(cutoff, self._stability_last_ts, time.monotonic())` after suppression so `_wait_stable` never evaluates pre-suppression cached frames.
   - Check `self._cancel_event.is_set()` in every poll/iteration and raise `CalibrationCancelled`; cap automatic suppression in `_wait_stable` (once per whole-frame episode and once per board-ROI episode, propagating `self._whole_suppression_exhausted = True` if whole-frame fails and skipping whole-frame retry if Pass-1 already exhausted it) and `_wait_lighting` (only when `allow_auto_suppress=True`, `reason == "frame_overexposed"`, and `request_controls` is callable, checked before any grab; only early-returning when `(not ran_suppress or res.succeeded) and whole_ok and gate.grid_visible and issue is None`, and never clearing `reason` to `None`).

## Review Focus

1. **Grab Budget on Stuck-254 Hardware/Fake (`<= 30` in `test_exposure_convergence_is_bounded_when_the_camera_never_comes_back`):** Exact count `1 + 20 + 1 + 5 + 1 = 28 <= 30` (`finally` restore accounts for the `+1`); `_apply_manual_exposure_step` uses 1 grab per step when `controls_effective is not None` after grab #1, 0 refinements when all steps stay `"over"`, and 0 extra re-apply grabs when `best_exposure is None` and `last_metrics` is `"over"`.
2. **Board-ROI Suppression vs Pass-2 `_converge_exposure` (`CameraManager(lock_exposure=True)` + `[75, 109]` / `best_hard_valid` Band):** When `_wait_stable` suppresses board glare (`board_median=155, whole_median=85`, or `board_median=95`), Pass-2 `_converge_exposure(quad=gate.quad)` sees `self._suppressed_exposure is not None` + `hard_gates_pass(metrics)` and verifies manual mode without calling `_lock_preconverged_exposure(request)` or re-enabling `3.0` (updating `metrics = reapplied_metrics` if re-apply succeeds, or clearing `self._suppressed_exposure = None` and raising `RuntimeError("manual exposure lock readback failed")` if recovery fails). If prior suppression only achieved `best_hard_valid` in `(195, 230)` (e.g., `215`), Pass-2 sees `needs_suppression(metrics)` first and attempts one refinement pass in manual mode without ever touching `3.0`.
3. **`metrics is None`, Rejected `best_exposure` Re-Apply, Overshoot Without Valid Step, & Underexposed Caller:** None of these crash (`AttributeError`/`TypeError`), leave `frame_underexposed` on a sunlit room (`_last_over_verified` restored if overshoot leaves `"under"` with `best_exposure is None`), return false `succeeded=True`, or continue with `controls_effective=False`.
4. **Mid-Flash `LightingInterrupted("frame_overexposed")`, `grid_visible == False`, & `recheck_lighting()` with `quad`:** `_wait_lighting` checks `request_controls` before grabbing (preserving `L1140` & `L3699`), propagates `no_frames`, returns early ONLY when `(not ran_suppress or res.succeeded) and whole_ok and gate.grid_visible and issue is None` (otherwise keeps a non-None `reason` and pauses in `lighting_paused`, preventing `grid_rois_unavailable` or `pause_reason=None` UI breaks), and `recheck_lighting()` passes `quad=gate.quad if gate.grid_visible else None` to `_converge_exposure(force_auto=True, quad=...)`.
5. **Cancellation & Existing `RestoringFakeCapture` Tests:** Cancelling during `_suppress_overexposure` raises `CalibrationCancelled` immediately (`phase == "cancelled"`) and restores the pre-run snapshot; all existing `RestoringFakeCapture` tests (`L1766–2499`) stay green via the honest `current_exposure == 140.0` V4L2-retention fix.

---

## File Map

- **Create:** `katrain/vision/exposure_suppression.py`
  - Pure exposure metrics (`ExposureMetrics` with paired-field validation, `SuppressionResult`), hard-gate/convergence/suppression predicates (`hard_gates_pass`, `needs_suppression`, `is_in_convergence_band`, `classify_suppression_metrics`), and idempotent `ExposureSuppressionPlanner` state machine.
- **Create:** `tests/test_vision/test_exposure_suppression.py`
  - Unit tests pinning paired-board validation, predicates, board-ROI surround tolerance (`> 40` whole-safe floor vs `<= 40` crushed), ladder progression, overshoot refinement (normal bracket & step-0 upper-bounded by `166.0`), idempotent `next_exposure()`, floor exhaustion, and best-hard-valid selection.
- **Modify:** `katrain/web/core/geometry_calibration_service.py`
  - Track `_suppressed_exposure` & `_whole_suppression_exhausted`; add `_grab_frame`, `_measure_exposure_metrics`, `_metrics_from_frame`, `_apply_manual_exposure_step`, `_recover_clean_manual_controls`, `_suppress_overexposure`; update `_in_target_band`, `_converge_exposure(..., force_auto=False, quad=None)`, `_wait_lighting(..., allow_auto_suppress=False)`, `_wait_stable`, and `_run()`.
- **Modify:** `tests/test_geometry_calibration_service.py`
  - Update `RestoringFakeCapture.grab_fresh` (`L1754`) for AE handover retention (`current_exposure == 140.0`), and add 10 focused integration tests covering every Review Focus item.

---

### Task 1: Pure Software Exposure Suppression Planner (`katrain/vision/exposure_suppression.py`)

**Files:**
- Create: `katrain/vision/exposure_suppression.py`
- Test: `tests/test_vision/test_exposure_suppression.py`

**Interfaces (consumed by Task 2):**
- Constants:
  - `SUPPRESSION_LADDER: tuple[float, ...] = (100.0, 50.0, 20.0, 8.0, 2.0)`
  - `INITIAL_UPPER_BOUND: float = 166.0`
  - `WHOLE_TARGET_LO: float = 120.0`, `WHOLE_TARGET_HI: float = 190.0`, `WHOLE_CLIP_TARGET_MAX: float = 0.10`
  - `WHOLE_HARD_MIN_MEDIAN: float = 35.0`, `WHOLE_HARD_MAX_MEDIAN: float = 245.0`, `WHOLE_HARD_CLIP_MAX: float = 0.35`
  - `WHOLE_SUPPRESS_MIN_MEDIAN: float = 65.0`, `WHOLE_SAFE_MIN_MEDIAN: float = 40.0`
  - `BOARD_TARGET_LO: float = 110.0`, `BOARD_TARGET_HI: float = 195.0`, `BOARD_CLIP_TARGET_MAX: float = 0.08`
  - `BOARD_HARD_MIN_MEDIAN: float = 50.0`, `BOARD_HARD_MAX_MEDIAN: float = 230.0`, `BOARD_HARD_CLIP_MAX: float = 0.10`
  - `BOARD_SUPPRESS_MIN_MEDIAN: float = 75.0`
  - `MAX_REFINEMENT_STEPS: int = 2`, `MIN_STEP_DELTA: float = 2.0`
- Types:
  - `@dataclass(frozen=True) class ExposureMetrics:` (`whole_median: float`, `whole_clip_frac: float`, `board_median: float | None = None`, `board_clip_frac: float | None = None`) — `__post_init__` raises `ValueError` if only one of `board_median` / `board_clip_frac` is `None`.
  - `@dataclass(frozen=True) class SuppressionResult:` (`succeeded: bool`, `reason: str`, `applied_exposure: float | None`, `steps: int`, `initial_metrics: ExposureMetrics`, `final_metrics: ExposureMetrics | None`)
- Functions & Class:
  - `hard_gates_pass(metrics: ExposureMetrics) -> bool`
  - `needs_suppression(metrics: ExposureMetrics) -> bool`
  - `is_in_convergence_band(metrics: ExposureMetrics) -> bool`
  - `classify_suppression_metrics(metrics: ExposureMetrics) -> str` (`"over" | "under" | "ok"`)
  - `class ExposureSuppressionPlanner` (`next_exposure() -> float | None` [idempotent/pure], `observe(exposure: float, metrics: ExposureMetrics) -> str`, `accepted`, `best_exposure`, `best_metrics`, `last_over_exposure`)

- [ ] **Step 1: Write the failing unit tests in `tests/test_vision/test_exposure_suppression.py`**

```python
import pytest

from katrain.vision.exposure_suppression import (
    SUPPRESSION_LADDER,
    ExposureMetrics,
    ExposureSuppressionPlanner,
    classify_suppression_metrics,
    hard_gates_pass,
    is_in_convergence_band,
    needs_suppression,
)


def test_exposure_metrics_requires_paired_board_fields():
    with pytest.raises(ValueError, match="paired"):
        ExposureMetrics(whole_median=140.0, whole_clip_frac=0.0, board_median=180.0)
    with pytest.raises(ValueError, match="paired"):
        ExposureMetrics(whole_median=140.0, whole_clip_frac=0.0, board_clip_frac=0.01)


def test_predicates_whole_frame_dark_normal_over_and_highlight_clip():
    dark = ExposureMetrics(whole_median=95.0, whole_clip_frac=0.0)
    normal = ExposureMetrics(whole_median=150.0, whole_clip_frac=0.01)
    bright_med = ExposureMetrics(whole_median=195.0, whole_clip_frac=0.02)
    glare_spot = ExposureMetrics(whole_median=155.0, whole_clip_frac=0.18)
    edge_clip = ExposureMetrics(whole_median=150.0, whole_clip_frac=0.10)

    assert not needs_suppression(dark)
    assert not is_in_convergence_band(dark)
    assert hard_gates_pass(dark)
    assert classify_suppression_metrics(dark) == "ok"

    assert not needs_suppression(normal)
    assert is_in_convergence_band(normal)
    assert hard_gates_pass(normal)
    assert classify_suppression_metrics(normal) == "ok"

    assert needs_suppression(bright_med)
    assert not is_in_convergence_band(bright_med)
    assert hard_gates_pass(bright_med)
    assert classify_suppression_metrics(bright_med) == "over"

    assert needs_suppression(glare_spot)
    assert not is_in_convergence_band(glare_spot)
    assert classify_suppression_metrics(glare_spot) == "over"

    assert needs_suppression(edge_clip)
    assert classify_suppression_metrics(edge_clip) == "over"


def test_predicates_board_roi_allows_dark_surround_and_enforces_whole_safety():
    sunlit_board = ExposureMetrics(
        whole_median=145.0, whole_clip_frac=0.02, board_median=236.0, board_clip_frac=0.18
    )
    assert needs_suppression(sunlit_board)
    assert not is_in_convergence_band(sunlit_board)
    assert not hard_gates_pass(sunlit_board)
    assert classify_suppression_metrics(sunlit_board) == "over"

    suppressed = ExposureMetrics(whole_median=85.0, whole_clip_frac=0.0, board_median=155.0, board_clip_frac=0.0)
    assert not needs_suppression(suppressed)
    assert is_in_convergence_band(suppressed)
    assert hard_gates_pass(suppressed)
    assert classify_suppression_metrics(suppressed) == "ok"

    whole_blown_board_ok = ExposureMetrics(
        whole_median=246.0, whole_clip_frac=0.12, board_median=155.0, board_clip_frac=0.0
    )
    assert needs_suppression(whole_blown_board_ok)
    assert not hard_gates_pass(whole_blown_board_ok)
    assert not is_in_convergence_band(whole_blown_board_ok)
    assert classify_suppression_metrics(whole_blown_board_ok) == "over"

    crushed_surround = ExposureMetrics(
        whole_median=38.0, whole_clip_frac=0.0, board_median=115.0, board_clip_frac=0.0
    )
    assert not hard_gates_pass(crushed_surround)
    assert not is_in_convergence_band(crushed_surround)
    assert classify_suppression_metrics(crushed_surround) == "under"


def test_planner_stops_at_first_ok_step_and_next_exposure_is_idempotent():
    planner = ExposureSuppressionPlanner()
    assert planner.next_exposure() == 100.0
    assert planner.next_exposure() == 100.0
    assert planner.observe(100.0, ExposureMetrics(210.0, 0.12)) == "continue"
    assert planner.next_exposure() == 50.0
    assert planner.observe(50.0, ExposureMetrics(145.0, 0.01)) == "accepted"
    assert planner.accepted is True
    assert planner.best_exposure == 50.0
    assert planner.next_exposure() is None


def test_planner_overshoot_refines_midpoint_bounded():
    planner = ExposureSuppressionPlanner()
    assert planner.next_exposure() == 100.0
    assert planner.observe(100.0, ExposureMetrics(220.0, 0.25)) == "continue"
    assert planner.next_exposure() == 50.0
    assert planner.observe(50.0, ExposureMetrics(55.0, 0.0)) == "continue"
    assert planner.next_exposure() == 75.0
    assert planner.observe(75.0, ExposureMetrics(135.0, 0.01)) == "accepted"
    assert planner.accepted is True
    assert planner.best_exposure == 75.0


def test_planner_step0_overshoot_refines_both_directions_within_max_refinements():
    planner = ExposureSuppressionPlanner()
    assert planner.next_exposure() == 100.0
    assert planner.observe(100.0, ExposureMetrics(52.0, 0.0)) == "continue"
    assert planner.next_exposure() == 133.0
    assert planner.observe(133.0, ExposureMetrics(60.0, 0.0)) == "continue"
    assert planner.next_exposure() == 150.0
    assert planner.observe(150.0, ExposureMetrics(150.0, 0.01)) == "accepted"
    assert planner.best_exposure == 150.0

    planner2 = ExposureSuppressionPlanner()
    assert planner2.observe(100.0, ExposureMetrics(52.0, 0.0)) == "continue"
    assert planner2.next_exposure() == 133.0
    assert planner2.observe(133.0, ExposureMetrics(60.0, 0.0)) == "continue"
    assert planner2.next_exposure() == 150.0
    assert planner2.observe(150.0, ExposureMetrics(62.0, 0.0)) == "exhausted"
    assert planner2.next_exposure() is None


def test_planner_exhausts_without_refinement_when_always_overexposed():
    planner = ExposureSuppressionPlanner()
    tried = []
    outcome = None
    while (exp := planner.next_exposure()) is not None:
        tried.append(exp)
        outcome = planner.observe(exp, ExposureMetrics(252.0, 0.70))
    assert tuple(tried) == SUPPRESSION_LADDER
    assert outcome == "exhausted"
    assert planner.accepted is False
    assert planner.best_exposure is None
    assert planner.last_over_exposure == SUPPRESSION_LADDER[-1]


def test_planner_tracks_best_hard_valid_when_target_band_missed():
    planner = ExposureSuppressionPlanner()
    assert planner.next_exposure() == 100.0
    assert planner.observe(100.0, ExposureMetrics(225.0, 0.12)) == "continue"
    assert planner.next_exposure() == 50.0
    assert planner.observe(50.0, ExposureMetrics(50.0, 0.0)) == "continue"
    assert planner.next_exposure() == 75.0
    assert planner.observe(75.0, ExposureMetrics(58.0, 0.0)) == "continue"
    assert planner.next_exposure() == 88.0
    assert planner.observe(88.0, ExposureMetrics(200.0, 0.05)) == "exhausted"
    assert planner.accepted is False
    assert planner.best_exposure == 88.0
```

- [ ] **Step 2: Run test to verify RED**

Run: `CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest tests/test_vision/test_exposure_suppression.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'katrain.vision.exposure_suppression'`.

- [ ] **Step 3: Implement `katrain/vision/exposure_suppression.py`**

```python
"""Calibration-only downward software exposure suppression state machine.

Pure, camera-free planning for recovering from strong light or localized
white-board glare when RK3562 hardware auto-exposure leaves calibration above
acceptable highlight bounds.
"""

from __future__ import annotations

from dataclasses import dataclass

SUPPRESSION_LADDER: tuple[float, ...] = (100.0, 50.0, 20.0, 8.0, 2.0)
INITIAL_UPPER_BOUND: float = 166.0

WHOLE_TARGET_LO: float = 120.0
WHOLE_TARGET_HI: float = 190.0
WHOLE_CLIP_TARGET_MAX: float = 0.10
WHOLE_HARD_MIN_MEDIAN: float = 35.0
WHOLE_HARD_MAX_MEDIAN: float = 245.0
WHOLE_HARD_CLIP_MAX: float = 0.35
WHOLE_SUPPRESS_MIN_MEDIAN: float = 65.0
WHOLE_SAFE_MIN_MEDIAN: float = 40.0

BOARD_TARGET_LO: float = 110.0
BOARD_TARGET_HI: float = 195.0
BOARD_CLIP_TARGET_MAX: float = 0.08
BOARD_HARD_MIN_MEDIAN: float = 50.0
BOARD_HARD_MAX_MEDIAN: float = 230.0
BOARD_HARD_CLIP_MAX: float = 0.10
BOARD_SUPPRESS_MIN_MEDIAN: float = 75.0

MAX_REFINEMENT_STEPS: int = 2
MIN_STEP_DELTA: float = 2.0


@dataclass(frozen=True)
class ExposureMetrics:
    whole_median: float
    whole_clip_frac: float
    board_median: float | None = None
    board_clip_frac: float | None = None

    def __post_init__(self) -> None:
        if (self.board_median is None) != (self.board_clip_frac is None):
            raise ValueError("board_median and board_clip_frac must be paired")


@dataclass(frozen=True)
class SuppressionResult:
    succeeded: bool
    reason: str
    applied_exposure: float | None
    steps: int
    initial_metrics: ExposureMetrics
    final_metrics: ExposureMetrics | None


def _has_board_metrics(metrics: ExposureMetrics) -> bool:
    return metrics.board_median is not None and metrics.board_clip_frac is not None


def _whole_hard_gates_pass(metrics: ExposureMetrics, *, whole_min: float = WHOLE_HARD_MIN_MEDIAN) -> bool:
    return (
        whole_min < metrics.whole_median < WHOLE_HARD_MAX_MEDIAN
        and metrics.whole_clip_frac < WHOLE_HARD_CLIP_MAX
    )


def hard_gates_pass(metrics: ExposureMetrics) -> bool:
    """True when all active exposure gates (whole frame, and board ROI if present) pass."""
    if _has_board_metrics(metrics):
        return (
            _whole_hard_gates_pass(metrics, whole_min=WHOLE_SAFE_MIN_MEDIAN)
            and BOARD_HARD_MIN_MEDIAN < metrics.board_median < BOARD_HARD_MAX_MEDIAN
            and metrics.board_clip_frac < BOARD_HARD_CLIP_MAX
        )
    return _whole_hard_gates_pass(metrics, whole_min=WHOLE_HARD_MIN_MEDIAN)


def needs_suppression(metrics: ExposureMetrics) -> bool:
    """True only for highlight/overexposure (never triggers on dark/underexposed frames)."""
    if _has_board_metrics(metrics):
        return (
            metrics.board_median > BOARD_TARGET_HI
            or metrics.board_clip_frac >= BOARD_CLIP_TARGET_MAX
            or metrics.whole_median >= WHOLE_HARD_MAX_MEDIAN
            or metrics.whole_clip_frac >= WHOLE_HARD_CLIP_MAX
        )
    return metrics.whole_median > WHOLE_TARGET_HI or metrics.whole_clip_frac >= WHOLE_CLIP_TARGET_MAX


def is_in_convergence_band(metrics: ExposureMetrics) -> bool:
    """True when hardware AE or suppression reached the target band safely."""
    if _has_board_metrics(metrics):
        return (
            BOARD_TARGET_LO <= metrics.board_median <= BOARD_TARGET_HI
            and metrics.board_clip_frac < BOARD_CLIP_TARGET_MAX
            and hard_gates_pass(metrics)
        )
    return (
        WHOLE_TARGET_LO <= metrics.whole_median <= WHOLE_TARGET_HI
        and metrics.whole_clip_frac < WHOLE_CLIP_TARGET_MAX
    )


def classify_suppression_metrics(metrics: ExposureMetrics) -> str:
    """Classify a candidate exposure step as 'over', 'under', or 'ok'."""
    if needs_suppression(metrics):
        return "over"
    if _has_board_metrics(metrics):
        if metrics.board_median < BOARD_SUPPRESS_MIN_MEDIAN or metrics.whole_median <= WHOLE_SAFE_MIN_MEDIAN:
            return "under"
        return "ok"
    if metrics.whole_median < WHOLE_SUPPRESS_MIN_MEDIAN:
        return "under"
    return "ok"


def _quality_score(metrics: ExposureMetrics) -> tuple[float, float, float, float]:
    if _has_board_metrics(metrics):
        return (
            max(0.0, metrics.board_clip_frac - BOARD_CLIP_TARGET_MAX),
            1.0 if metrics.board_median < BOARD_SUPPRESS_MIN_MEDIAN else 0.0,
            abs(metrics.board_median - 150.0),
            metrics.board_clip_frac,
        )
    return (
        max(0.0, metrics.whole_clip_frac - WHOLE_CLIP_TARGET_MAX),
        1.0 if metrics.whole_median < WHOLE_SUPPRESS_MIN_MEDIAN else 0.0,
        abs(metrics.whole_median - 150.0),
        metrics.whole_clip_frac,
    )


class ExposureSuppressionPlanner:
    """Deterministic downward exposure ladder + bounded midpoint refinement."""

    def __init__(
        self,
        *,
        ladder: tuple[float, ...] = SUPPRESSION_LADDER,
        initial_upper_bound: float = INITIAL_UPPER_BOUND,
        max_refinements: int = MAX_REFINEMENT_STEPS,
        min_step_delta: float = MIN_STEP_DELTA,
    ) -> None:
        self._ladder = tuple(float(v) for v in ladder)
        self._initial_upper_bound = float(initial_upper_bound)
        self._max_refinements = int(max_refinements)
        self._min_step_delta = float(min_step_delta)
        self._ladder_idx = 0
        self._last_over: float | None = None
        self._first_under: float | None = None
        self._refining = False
        self._refinements_used = 0
        self._tried: set[float] = set()
        self._accepted_pair: tuple[float, ExposureMetrics] | None = None
        self._best_hard: tuple[float, ExposureMetrics, tuple[float, float, float, float]] | None = None

    @property
    def accepted(self) -> bool:
        return self._accepted_pair is not None

    @property
    def last_over_exposure(self) -> float | None:
        return self._last_over

    @property
    def best_exposure(self) -> float | None:
        if self._accepted_pair is not None:
            return self._accepted_pair[0]
        if self._best_hard is not None:
            return self._best_hard[0]
        return None

    @property
    def best_metrics(self) -> ExposureMetrics | None:
        if self._accepted_pair is not None:
            return self._accepted_pair[1]
        if self._best_hard is not None:
            return self._best_hard[1]
        return None

    def next_exposure(self) -> float | None:
        """Pure/idempotent query for the next untried exposure value, or None when done."""
        if self._accepted_pair is not None:
            return None
        if not self._refining:
            idx = self._ladder_idx
            while idx < len(self._ladder):
                cand = self._ladder[idx]
                if cand not in self._tried:
                    return cand
                idx += 1
            return None
        if self._first_under is None or self._refinements_used >= self._max_refinements:
            return None
        hi = self._last_over if self._last_over is not None else self._initial_upper_bound
        lo = self._first_under
        if hi <= lo or (hi - lo) < self._min_step_delta:
            return None
        cand = float(round((hi + lo) / 2.0))
        if cand in self._tried or cand <= lo or cand >= hi:
            return None
        return cand

    def observe(self, exposure: float, metrics: ExposureMetrics) -> str:
        """Record metrics for ``exposure`` and return 'accepted', 'continue', or 'exhausted'."""
        exp = float(exposure)
        self._tried.add(exp)
        if not self._refining:
            while self._ladder_idx < len(self._ladder) and self._ladder[self._ladder_idx] in self._tried:
                self._ladder_idx += 1
        else:
            self._refinements_used += 1

        if hard_gates_pass(metrics):
            score = _quality_score(metrics)
            if self._best_hard is None or score < self._best_hard[2]:
                self._best_hard = (exp, metrics, score)

        state = classify_suppression_metrics(metrics)
        if state == "ok":
            self._accepted_pair = (exp, metrics)
            return "accepted"
        if state == "over":
            self._last_over = exp
        else:
            self._first_under = exp
            self._refining = True
        return "continue" if self.next_exposure() is not None else "exhausted"
```

- [ ] **Step 4: Format and run Task 1 tests to verify GREEN**

Run:
```bash
/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/black -l 120 katrain/vision/exposure_suppression.py tests/test_vision/test_exposure_suppression.py
CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest tests/test_vision/test_exposure_suppression.py -v
```
Expected: All PASS (0 failed).

- [ ] **Step 5: Commit Task 1**

```bash
git add katrain/vision/exposure_suppression.py tests/test_vision/test_exposure_suppression.py
git commit -m "feat(vision): add calibration software exposure suppression planner"
```

---

### Task 2: Integrate Calibration Software Exposure Suppression in `GeometryCalibrationService`

**Files:**
- Modify: `katrain/web/core/geometry_calibration_service.py`
- Test: `tests/test_geometry_calibration_service.py`

**Interfaces:**
- Consumes from Task 1 (`katrain.vision.exposure_suppression`):
  - `ExposureMetrics`, `ExposureSuppressionPlanner`, `SuppressionResult`, `WHOLE_CLIP_TARGET_MAX`, `classify_suppression_metrics`, `hard_gates_pass`, `is_in_convergence_band`, `needs_suppression`
- Adds / updates on `GeometryCalibrationService`:
  - Class constants: `EXPOSURE_CLIP_TARGET_MAX = WHOLE_CLIP_TARGET_MAX`, `EXPOSURE_SUPPRESS_SETTLE_MS = 250.0`, `EXPOSURE_SUPPRESS_TIMEOUT_S = 10.0`
  - Attributes initialized in `__init__`, reset at `_run()` entry & cleaned in `_run()` `finally`: `self._suppressed_exposure: float | None = None`, `self._whole_suppression_exhausted: bool = False`
  - Methods:
    - `@staticmethod def _grab_frame(grab, *, after_ts: float | None = None, settle_ms: float = 0.0)`
    - `@staticmethod def _metrics_from_frame(frame, *, quad=None) -> ExposureMetrics`
    - `def _measure_exposure_metrics(self, grab, *, quad=None, after_ts: float | None = None, settle_ms: float = 0.0) -> ExposureMetrics | None:`
    - `def _in_target_band(self, stats: dict) -> bool:`
    - `def _apply_manual_exposure_step(self, grab, request, exposure: float, *, quad=None) -> tuple[ExposureMetrics | None, bool]:`
    - `def _recover_clean_manual_controls(self, grab, request, fallback_exposure: float | None, *, quad=None) -> tuple[ExposureMetrics | None, bool, float | None]:`
    - `def _suppress_overexposure(self, grab, request, *, initial_metrics: ExposureMetrics, quad=None) -> SuppressionResult:`
    - `def _converge_exposure(self, *, force_auto: bool = False, quad=None) -> None:`
    - `def _wait_lighting(self, reason: str, gate: CalibrationStabilityGate, *, allow_auto_suppress: bool = False) -> None:`

- [ ] **Step 1: Update `RestoringFakeCapture` & add 10 integration tests in `tests/test_geometry_calibration_service.py`**

1. Update `RestoringFakeCapture.grab_fresh` (`tests/test_geometry_calibration_service.py:1754`) so once hardware AE sets `current_exposure == 140.0`, switching back to manual preserves `level = 150`:
   ```python
   level = (
       150
       if self.current_auto_exposure == CAMERA_AUTO_EXPOSURE_ON or self.current_exposure == 140.0
       else self.initial_level
   )
   ```
2. Add local helper `_render_grid_frame(surround_level: int, cell_level: int, line_level: int, *, glare_patch: bool = False) -> np.ndarray` and `_SuppressibleOverexposureCapture(FakeCapture)`:
   - `_render_grid_frame`: builds `(360, 640, 3)` filled with `surround_level`; fills the `220x220` board (`21%` of `360x640`, `[70:290, 210:430]`) with `cell_level`; when `glare_patch=True`, paints a `100x100` saturated `(255, 255, 255)` patch (`[130:230, 270:370]`, yielding `board_clip_frac > 0.12` while `whole_clip_frac < 0.05`) **BEFORE** drawing the `19x19` grid lines (`line_level`, thickness `2`) so `find_visible_grid`'s `_grid_scores` keeps `min(scores) >= 3.5` and detects `quad` cleanly while `check_grid_lighting` fails with `"frame_overexposed"`.
   - `_SuppressibleOverexposureCapture`: configurable `ae_frame_fn`, `manual_frame_fn(exposure)`, `reject_exposure: bool | float = False`, `reject_all_manual_recovery: bool = False`, `fail_best_reapply: bool = False`, `on_control: Callable | None = None`, `lock_exposure_strict: bool = False` (asserts no `request(auto_exposure=1.0, exposure=None)` arrives while suppressed).
3. Add these 10 tests:
   - `test_converge_triggers_software_suppression_when_hardware_ae_stays_overexposed(tmp_path)`: AE stuck at `240`, `exposure <= 50` yields `150` -> succeeds, `restore_auto_exposure_on_success=True` restores `CAMERA_AUTO_EXPOSURE_ON`, `persist_state` gets `"hardware_auto_then_lock"`, and handover log excludes suppression lines.
   - `test_converge_never_suppresses_when_underexposed(tmp_path)`: AE stuck at `95` -> `all(exp is None for exp, _ in capture.control_calls)`.
   - `test_converge_suppresses_high_clip_even_when_whole_median_in_band(tmp_path)`: uniform `160` background with `25%` saturated hotspot (`255`) until `exposure <= 50` -> suppresses and completes.
   - `test_wait_stable_auto_suppresses_board_roi_overexposure_and_second_converge_preserves_it(tmp_path)`: `_render_grid_frame(125, 242, 205, glare_patch=True)` when unsuppressed (`whole_median=125` passes Pass-1; `board_median~235, board_clip>0.12` fails `check_grid_lighting`) -> `<= 50` renders `_render_grid_frame(85, 155, 110)` with `lock_exposure_strict=True`. Asserts calibration completes `ready`, never enters `lighting_paused`, final `current_exposure == 50.0`, and Pass-2 sends NO `(None, 1.0)` relock.
   - `test_suppression_restores_verified_manual_lock_when_driver_rejects_exposure_write(tmp_path)`: `reject_exposure=True` -> cleans back to `controls_effective is True` manual mode via fallback, enters `lighting_paused` with `pause_reason="frame_overexposed"`, never leaves `controls_effective=False`.
   - `test_suppression_raises_when_manual_recovery_fails_completely(tmp_path)`: covers BOTH `_suppress_overexposure` (`reject_exposure=True, reject_all_manual_recovery=True`) AND Branch-1 (`_verify_manual_exposure_lock` fails, re-apply `_suppressed_exposure` fails, `_recover_clean_manual_controls` returns `ok=False`, AND variant where `_recover_clean_manual_controls` returns `ok=True` clears `self._suppressed_exposure` instead of logging `keep-suppressed`) -> raises `RuntimeError("manual exposure lock readback failed")` (`phase == "failed"`), NEVER commits calibration or runs LED flashes with `controls_effective=False`.
   - `test_suppression_overshoot_restores_best_valid_step(tmp_path)`: covers three subcases: (a) `100 -> 215 (clip=0.12)` (hard-valid), `50 -> 55` (`"under"`), `75 -> 58` (`"under"`), `88 -> 200 (clip=0.05)` -> chooses `88.0`; (b) **re-apply distinct from final step**: `100 -> 215 (clip=0.05)` (hard-valid), `50 -> 25` (`< 35`, hard-invalid), `75 -> 30` (hard-invalid), `88 -> 32` (hard-invalid) -> `current_applied == 88.0 != best_exposure == 100.0`, exercises post-loop re-apply to `100.0`; (c) **overshoot with NO hard-valid step**: `100 -> 252`, `50 -> 25` -> restores `last_over_verified=100.0` (`final_metrics` updated to restored frame, so sunlit room does not falsely report `frame_underexposed`).
   - `test_mid_flash_overexposure_auto_suppresses_once_before_lighting_paused(tmp_path)`: parametrized `(recovers=True, recovers=False)` -> `LightingInterrupted("frame_overexposed")` on capture with `request_controls` auto-suppresses once and recovers `ready` when recoverable, or enters `lighting_paused` (`pause_reason="frame_overexposed"`) without infinite loops when unrecoverable.
   - `test_wait_lighting_auto_suppress_does_not_skip_pause_when_grid_hidden(tmp_path)`: when `allow_auto_suppress=True` sees `whole_ok=True` after suppression (or already `needs_suppression=False`) while `grid_visible == False`, it does NOT return early and preserves `pause_reason == "frame_overexposed"` (never `None`).
   - `test_suppression_respects_cancel_event(tmp_path)`: `service.cancel()` during step 1 raises `CalibrationCancelled`, ends in `phase == "cancelled"`, and restores original snapshot.

- [ ] **Step 2: Run new tests to confirm RED**

Run:
```bash
CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest tests/test_geometry_calibration_service.py -k "suppression or auto_suppresses or never_suppresses or high_clip or skip_pause" -v
```
Expected: FAIL because suppression integration hooks do not exist yet.

- [ ] **Step 3: Implement Task 2 edits in `katrain/web/core/geometry_calibration_service.py`**

Implement the exact methods and behaviors below:

1. **Imports & constants:** Import `check_grid_lighting` (already imported) and from `katrain.vision.exposure_suppression` import `ExposureMetrics`, `ExposureSuppressionPlanner`, `SuppressionResult`, `WHOLE_CLIP_TARGET_MAX`, `classify_suppression_metrics`, `hard_gates_pass`, `is_in_convergence_band`, `needs_suppression`. Define class constants:
   ```python
   EXPOSURE_CLIP_TARGET_MAX = WHOLE_CLIP_TARGET_MAX
   EXPOSURE_SUPPRESS_SETTLE_MS = 250.0
   EXPOSURE_SUPPRESS_TIMEOUT_S = 10.0
   ```
   Initialize `self._suppressed_exposure: float | None = None` and `self._whole_suppression_exhausted: bool = False` in `__init__`; reset both at the top of `_run()` and clear `self._suppressed_exposure = None` in `_run()` `finally`.
2. **Frame acquisition & metrics helpers:**
   - `_grab_frame(grab, *, after_ts=None, settle_ms=0.0)`: calls `grab(after_ts=after_ts, settle_ms=settle_ms)` when `after_ts is not None` (falling back to `grab(settle_ms=settle_ms)` only on `TypeError`), else `grab(settle_ms=settle_ms)`. Never passes `timeout=`.
   - `_metrics_from_frame(frame, *, quad=None) -> ExposureMetrics`: computes `whole = check_frame_exposure(frame)[2]`; when `quad is not None`, computes `board = check_grid_lighting(frame, quad)[1]` and returns `ExposureMetrics(whole["median"], whole["clip_frac"], board["board_median"], board["board_clip_frac"])`; else returns `ExposureMetrics(whole["median"], whole["clip_frac"])`.
   - `_measure_exposure_metrics(self, grab, *, quad=None, after_ts=None, settle_ms=0.0) -> ExposureMetrics | None`: fetches `frame, _seq, _ts = self._grab_frame(...)`; returns `None` if `frame is None`, else `self._metrics_from_frame(frame, quad=quad)`.
   - `_in_target_band(self, stats: dict) -> bool`: returns `self.EXPOSURE_TARGET_LO <= stats["median"] <= self.EXPOSURE_TARGET_HI and stats["clip_frac"] < self.EXPOSURE_CLIP_TARGET_MAX`.
3. **`_apply_manual_exposure_step(self, grab, request, exposure: float, *, quad=None)`:**
   - Check `if self._cancel_event.is_set(): raise CalibrationCancelled(...)`.
   - `req_ts = time.monotonic()`; `request(auto_exposure=CAMERA_AUTO_EXPOSURE_MANUAL, exposure=float(exposure))`.
   - Fetch grab #1 via `_grab_frame(grab, after_ts=req_ts, settle_ms=self.EXPOSURE_SUPPRESS_SETTLE_MS)`; check `self._cancel_event.is_set()`.
   - If `getattr(self.capture, "controls_effective", None) is None`: poll `deadline = req_ts + min(self.EXPOSURE_CONTROL_VERIFY_TIMEOUT_S, 3.0)` waiting with `self._cancel_event.wait(min(self.EXPOSURE_CONTROL_VERIFY_POLL_S, max(0.0, deadline - time.monotonic())))` until `controls_effective is not None` or deadline/cancel; if resolved `True`, fetch one fresh settled frame via `_grab_frame(grab, after_ts=time.monotonic(), settle_ms=self.EXPOSURE_SUPPRESS_SETTLE_MS)`.
   - Compute `mode = self._finite_control_readback(getattr(self.capture, "current_auto_exposure", None))` and `verified_ok = bool(getattr(self.capture, "controls_effective", None) is True and mode is not None and _auto_exposure_readback_matches(CAMERA_AUTO_EXPOSURE_MANUAL, mode))`.
   - Return `(self._metrics_from_frame(frame, quad=quad) if frame is not None else None, verified_ok)`.
4. **`_recover_clean_manual_controls(self, grab, request, fallback_exposure: float | None, *, quad=None)`:**
   - If `fallback_exposure is not None`: call `metrics, verified_ok = self._apply_manual_exposure_step(grab, request, fallback_exposure, quad=quad)`; if `verified_ok`: return `(metrics, True, fallback_exposure)`.
   - Fall through on `fallback_exposure is None` OR failed `fallback_exposure`: call `self._lock_preconverged_exposure(request)` and `_settled, completed = self._wait_for_exposure_controls(grab, cancellable=True)`. Compute `mode = self._finite_control_readback(getattr(self.capture, "current_auto_exposure", None))` and `ok = bool(completed and getattr(self.capture, "controls_effective", None) is True and mode is not None and _auto_exposure_readback_matches(CAMERA_AUTO_EXPOSURE_MANUAL, mode))`. Return `(None, ok, None)`.
5. **`_suppress_overexposure(self, grab, request, *, initial_metrics: ExposureMetrics, quad=None) -> SuppressionResult`:**
   - Check `self._cancel_event.is_set()`. If not `needs_suppression(initial_metrics)`: return `SuppressionResult(hard_gates_pass(initial_metrics), "already_ok" if hard_gates_pass(initial_metrics) else "not_overexposed", self._suppressed_exposure, 0, initial_metrics, initial_metrics)`.
   - Run `planner = ExposureSuppressionPlanner()` up to `EXPOSURE_SUPPRESS_TIMEOUT_S`. Track `steps = 0`, `current_applied = self._suppressed_exposure`, `last_verified = self._suppressed_exposure`, `last_over_verified: float | None = None`, `last_metrics: ExposureMetrics | None = None`, `reason = "exhausted"`.
   - On `not verified_ok` during loop:
     `fallback = planner.best_exposure if (planner.best_exposure is not None and planner.best_exposure != candidate) else (last_verified if last_verified != candidate else None)`
     Call `restored_metrics, recovered_ok, restored_exp = self._recover_clean_manual_controls(grab, request, fallback, quad=quad)`.
     If `not recovered_ok`: `self._suppressed_exposure = None; raise RuntimeError("manual exposure lock readback failed")`.
     Else: update `self._suppressed_exposure = restored_exp if (restored_exp is not None and restored_metrics is not None and hard_gates_pass(restored_metrics)) else None`, log warning `"geometry exposure suppress aborted: step exposure=%.1f rejected; restored=%s"`, and return `SuppressionResult(False, "controls_rejected", restored_exp, steps, initial_metrics, restored_metrics or last_metrics)`.
   - On `metrics is None`: `reason = "no_frames"; break`.
   - Record `last_metrics = metrics`, track `last_over_verified = candidate` when `classify_suppression_metrics(metrics) == "over"`, call `status = planner.observe(candidate, metrics)`, break on `"accepted"`/`"exhausted"`.
   - Post-loop:
     - If `planner.best_exposure is not None`:
       - `target_best = planner.best_exposure`; `applied = None`
       - If `current_applied != target_best`: call `final_metrics, final_ok = self._apply_manual_exposure_step(...)`; if `not final_ok`: recover with `fallback = last_verified if last_verified != target_best else None`, raising `RuntimeError("manual exposure lock readback failed")` if `not recovered_ok`, else logging warning & returning `SuppressionResult(False, "controls_rejected", ...)`.
       - Else: `final_metrics = last_metrics`
       - Check `valid = final_metrics is not None and hard_gates_pass(final_metrics)`. Set `applied = target_best if valid else None`, `self._suppressed_exposure = applied`, `final_reason = "accepted" if planner.accepted and valid else ("best_valid" if valid else ("no_frames" if final_metrics is None else reason))`.
     - Else (`planner.best_exposure is None`):
       - If `last_metrics is not None and classify_suppression_metrics(last_metrics) == "under" and last_over_verified is not None and current_applied != last_over_verified`:
         `restored_metrics, ok = self._apply_manual_exposure_step(grab, request, last_over_verified, quad=quad)`
         If `not ok`: recover via `_, recovered_ok, _ = self._recover_clean_manual_controls(grab, request, None, quad=quad)`; if `not recovered_ok`: `self._suppressed_exposure = None; raise RuntimeError("manual exposure lock readback failed")`. Return `SuppressionResult(False, "controls_rejected", None, steps, initial_metrics, last_metrics)`.
         `last_metrics = restored_metrics or last_metrics`
       - Set `self._suppressed_exposure = None`, `valid = False`, `final_metrics = last_metrics`, `final_reason = reason`, `applied = None`.
     - Emit structured log (`logger.info` if `valid` else `logger.warning`):
       `"geometry exposure suppress: quad=%s start=(%.0f,%.3f,%s,%s) -> exposure=%s final=(%s,%s,%s,%s) (ok=%s steps=%d reason=%s)"` (strictly NOT containing `"-> manual, median now"` or `"converge: start"`).
     - Return `SuppressionResult(valid, final_reason, applied, steps, initial_metrics, final_metrics)`.
6. **`_converge_exposure(self, *, force_auto: bool = False, quad=None)`:**
   - If `force_auto`: clear `self._suppressed_exposure = None` and `self._whole_suppression_exhausted = False`.
   - Measure `metrics = self._measure_exposure_metrics(grab, quad=quad)`.
   - **Branch 1 (`not force_auto and self._suppressed_exposure is not None`)**:
     - If `metrics is not None and needs_suppression(metrics)`:
       `res = self._suppress_overexposure(grab, request, initial_metrics=metrics, quad=quad)`; if `quad is None and not res.succeeded`: `self._whole_suppression_exhausted = True`; `return`.
     - If `metrics is not None and hard_gates_pass(metrics)`:
       Try `self._verify_manual_exposure_lock()`; on `RuntimeError`, attempt `reapplied_metrics, verified_ok = self._apply_manual_exposure_step(grab, request, self._suppressed_exposure, quad=quad)`:
       - If `verified_ok`: update `metrics = reapplied_metrics`; if `metrics is None`: clear `self._suppressed_exposure = None` and fall through to hardware AE; elif `needs_suppression(metrics)`: run `res = self._suppress_overexposure(grab, request, initial_metrics=metrics, quad=quad)`; if `quad is None and not res.succeeded`: `self._whole_suppression_exhausted = True`; `return`; elif `not hard_gates_pass(metrics)`: clear `self._suppressed_exposure = None` and fall through to hardware AE.
       - Else (`not verified_ok`): clear `self._suppressed_exposure = None`, call `_, recovered_ok, _ = self._recover_clean_manual_controls(grab, request, None, quad=quad)`; if `not recovered_ok`: `raise RuntimeError("manual exposure lock readback failed")`; else fall through to normal convergence.
       Only if `self._suppressed_exposure is not None and metrics is not None and hard_gates_pass(metrics)`: log `logger.info("geometry exposure keep-suppressed: exposure=%.1f median=%.0f clip=%.3f board_median=%s board_clip=%s", ...)` and `return`.
     - Otherwise (`metrics is None` or scene dimmed `< hard_gates_pass`): clear `self._suppressed_exposure = None` and fall through to hardware AE.
   - **Short-circuit & Hardware AE Loop**: keep exact existing log lines (`"geometry exposure lock: ..."` and `"geometry exposure converge: median %s -> manual, median now %s ..."`). When building `settled_metrics` after `settled = _wait_for_manual_exposure_readback(...)`: ONLY build `settled_metrics` when `settled is not None` (using `ExposureMetrics(settled["median"], settled["clip_frac"])` when `quad is None`, or `_measure_exposure_metrics(grab, quad=quad)` when `quad is not None`). If `settled_metrics is not None and needs_suppression(settled_metrics)`: `res = self._suppress_overexposure(...)`; if `quad is None and not res.succeeded`: `self._whole_suppression_exhausted = True`.
7. **`_wait_stable`, `_wait_lighting`, & `_run()`:**
   - `_wait_stable`: initialize `tried_whole = self._whole_suppression_exhausted` and `tried_board = False`.
     - On `not whole_ok` with `whole_reason == "frame_overexposed"` and `not tried_whole` and `callable(getattr(self.capture, "request_controls", None))`: `tried_whole = True`; `res = self._suppress_overexposure(self.capture.grab_fresh, self.capture.request_controls, initial_metrics=self._metrics_from_frame(frame))`; if `res.succeeded`: `gate.reset(); cutoff = max(cutoff, self._stability_last_ts, time.monotonic()); continue`; else `self._whole_suppression_exhausted = True`.
     - On `issue == "frame_overexposed"` and `not tried_board` and `callable(getattr(self.capture, "request_controls", None))`: `tried_board = True`; `res = self._suppress_overexposure(self.capture.grab_fresh, self.capture.request_controls, initial_metrics=self._metrics_from_frame(frame, quad=gate.quad), quad=gate.quad)`; if `res.succeeded`: `gate.reset(); cutoff = max(cutoff, self._stability_last_ts, time.monotonic()); continue`.
     - On falling into `_wait_lighting(...)`: after return, `gate.reset(); tried_whole = self._whole_suppression_exhausted; tried_board = False; cutoff = max(cutoff, self._stability_last_ts, time.monotonic())`.
   - `_wait_lighting(self, reason, gate, *, allow_auto_suppress=False)`:
     - Only before entering loop when `allow_auto_suppress and reason == "frame_overexposed" and callable(getattr(self.capture, "request_controls", None)) and callable(getattr(self.capture, "grab_fresh", None))`:
       - Grab 1 clean frame (`_grab_stability_frame(gate, after_ts=max(time.monotonic(), cleared["shown_at"]), settle_ms=0.0)`), observe `gate.observe(frame)`, compute `quad = gate.quad if gate.grid_visible else None` and `metrics = self._metrics_from_frame(frame, quad=quad)`.
       - `ran_suppress = False; res = None`
       - If `needs_suppression(metrics)`: `ran_suppress = True`; `res = self._suppress_overexposure(self.capture.grab_fresh, self.capture.request_controls, initial_metrics=metrics, quad=quad)`; if `res.reason == "no_frames"`: `raise RuntimeError("no_frames")`.
       - If `not ran_suppress or res.succeeded`:
         grab verify frame via `_grab_stability_frame(gate, after_ts=max(time.monotonic(), self._stability_last_ts), settle_ms=0.0)`, run `whole_ok, whole_reason, _ = check_frame_exposure(verify)`, `gate.observe(verify)`, `issue, _ = check_grid_lighting(verify, gate.quad) if gate.grid_visible else (None, {})`. If `whole_ok and gate.grid_visible and issue is None`: log info, `gate.reset(); return`.
         Update `reason = (whole_reason if not whole_ok else issue) or reason`.
     - In `recheck_lighting()` loop: pass `quad=gate.quad if gate.grid_visible else None` to `self._converge_exposure(force_auto=True, quad=...)`.
   - `_run()`:
     - Pass `on_lighting=lambda reason: self._wait_lighting(reason, gate, allow_auto_suppress=True)` to `configure_live`.
     - Pass `quad=gate.quad if gate is not None and gate.grid_visible else None` to Pass-2 `self._converge_exposure(...)` at line 1058.

- [ ] **Step 4: Format and run full test + Gomoku contract verification**

Run:
```bash
/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/black -l 120 \
  katrain/vision/exposure_suppression.py \
  katrain/web/core/geometry_calibration_service.py \
  tests/test_vision/test_exposure_suppression.py \
  tests/test_geometry_calibration_service.py

CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q \
  tests/test_vision/test_exposure_suppression.py \
  tests/test_geometry_calibration_service.py \
  tests/test_vision/test_auto_exposure.py \
  tests/test_vision/test_calibration_stability.py \
  tests/test_camera_hub.py \
  tests/test_capture_service.py \
  tests/test_vision/test_worker_safety.py \
  tests/test_vision/test_worker_commands.py \
  tests/test_vision/test_led_glow.py

PYTHONPATH="$PWD:/Users/fan/Repositories/smartbox-software/gomoku/api" \
  CI=true /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/pytest -q \
  /Users/fan/Repositories/smartbox-software/gomoku/api/tests/test_vision_katrain_contract.py
```
Expected: All PASS (0 failed).

- [ ] **Step 5: Commit Task 2**

```bash
git add katrain/web/core/geometry_calibration_service.py tests/test_geometry_calibration_service.py
git commit -m "feat(vision): add calibration software exposure suppression under strong light"
```
