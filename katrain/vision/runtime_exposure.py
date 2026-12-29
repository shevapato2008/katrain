"""Runtime highlight-only exposure suppression state machine.

Monitors per-frame warped board brightness during gameplay and suppresses
hardware auto-exposure down a manual exposure ladder only when highlight
overexposure or localized per-cell glare is sustained. Recovers upward or
releases back to hardware AE once the scene darkens safely.
"""

from __future__ import annotations

from dataclasses import dataclass

from katrain.vision.auto_exposure import BrightnessStats, compute_ambient_proxy
from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON
from katrain.vision.exposure_suppression import (
    SUPPRESSION_LADDER,
    WHOLE_HARD_CLIP_MAX,
    WHOLE_HARD_MAX_MEDIAN,
)

RUNTIME_EXPOSURE_MIN: float = 2.0
RUNTIME_EXPOSURE_MAX: float = 1250.0
BASELINE_EXPOSURE: float = 166.0

RUNTIME_ENTER_MEDIAN: float = 195.0
RUNTIME_ENTER_CLIP: float = 0.08
RUNTIME_ENTER_CELL_CLIP: float = 0.30
RUNTIME_ENTER_FRAMES: int = 3

RUNTIME_RECOVERY_MEDIAN: float = 60.0
RUNTIME_RECOVERY_CLIP: float = 0.01
RUNTIME_RECOVERY_CELL_CLIP: float = 0.05
RUNTIME_SEVERE_DARK_MEDIAN: float = 35.0

RUNTIME_STEP_UP_FRAMES: int = 12
RUNTIME_STEP_UP_FACTOR: float = 1.5
RUNTIME_FAST_STEP_UP_FACTOR: float = 2.5

RUNTIME_RELEASE_EXPOSURE: float = 150.0
RUNTIME_RELEASE_MIN_EXPOSURE: float = 100.0
RUNTIME_RELEASE_AMBIENT_MAX: float = 165.0
RUNTIME_RELEASE_COOLDOWN_S: float = 30.0

RUNTIME_CEILING_HOLD_S: float = 60.0
RUNTIME_CEILING_DARKEN_RATIO: float = 0.6
RUNTIME_MIN_REFINE_GAP: float = 4.0

UVC_SETTLE_FRAMES: int = 3


@dataclass(frozen=True)
class ExposureAction:
    kind: str  # "none" | "set_manual" | "release_auto"
    exposure: float | None = None
    auto_exposure: float | None = None
    reason: str = ""


class RuntimeExposureSuppressor:
    """Pure, camera-free runtime highlight suppression and safe recovery controller."""

    def __init__(
        self,
        ladder: tuple[float, ...] = SUPPRESSION_LADDER,
        min_exposure: float = RUNTIME_EXPOSURE_MIN,
        max_exposure: float = RUNTIME_EXPOSURE_MAX,
    ) -> None:
        self._ladder = tuple(float(v) for v in ladder)
        self._min_exposure = float(min_exposure)
        self._max_exposure = float(max_exposure)
        self._mode: str = "hardware_ae"
        self._current_exposure: float | None = None
        self._inactive_latched: bool = False
        self._over_streak: int = 0
        self._recovery_streak: int = 0
        self._ceiling_exposure: float | None = None
        self._ceiling_ambient: float | None = None
        self._ceiling_until: float = 0.0
        self._refined_from_ceiling: bool = False
        self._last_release_at: float | None = None

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def current_exposure(self) -> float | None:
        return self._current_exposure

    @property
    def is_suppressed(self) -> bool:
        return self._mode == "suppressed_manual"

    @property
    def inactive_latched(self) -> bool:
        return self._inactive_latched

    def _quantize(self, value: float) -> float:
        clamped = min(self._max_exposure, max(self._min_exposure, float(value)))
        return float(round(clamped))

    @staticmethod
    def _is_overexposed(stats: BrightnessStats) -> bool:
        return (
            stats.median > RUNTIME_ENTER_MEDIAN
            or stats.clip_frac >= RUNTIME_ENTER_CLIP
            or stats.max_cell_clip_frac >= RUNTIME_ENTER_CELL_CLIP
            or stats.median >= WHOLE_HARD_MAX_MEDIAN
            or stats.clip_frac >= WHOLE_HARD_CLIP_MAX
        )

    def _clear_ceiling(self) -> None:
        self._ceiling_exposure = None
        self._ceiling_ambient = None
        self._ceiling_until = 0.0
        self._refined_from_ceiling = False

    def seed_suppressed(self, exposure: float) -> None:
        if self._inactive_latched:
            return
        self._mode = "suppressed_manual"
        self._current_exposure = self._quantize(exposure)
        self.clear_streaks()
        self._clear_ceiling()

    def clear_streaks(self) -> None:
        self._over_streak = 0
        self._recovery_streak = 0

    def reset(self) -> None:
        self._mode = "hardware_ae"
        self._current_exposure = None
        self._inactive_latched = False
        self.clear_streaks()
        self._clear_ceiling()
        self._last_release_at = None

    def mark_controls_ineffective(self) -> None:
        self._inactive_latched = True
        self._mode = "hardware_ae"
        self._current_exposure = None
        self.clear_streaks()
        self._clear_ceiling()

    def _next_step_down(self, current: float) -> float | None:
        for cand in self._ladder:
            q = self._quantize(cand)
            if q < current:
                return q
        if current > self._min_exposure:
            lowered = self._quantize(current * 0.5)
            if lowered >= current:
                lowered = self._quantize(current - 1.0)
            if lowered < current:
                return lowered
        return None

    def _emit_release(self, now: float, reason: str) -> ExposureAction:
        self._mode = "hardware_ae"
        self._current_exposure = None
        self.clear_streaks()
        self._clear_ceiling()
        self._last_release_at = now
        return ExposureAction("release_auto", None, CAMERA_AUTO_EXPOSURE_ON, reason)

    def observe(self, stats: BrightnessStats, now: float) -> ExposureAction:
        if self._inactive_latched:
            return ExposureAction("none", None, None, "inactive_latched")

        overexposed = self._is_overexposed(stats)

        if self._mode == "hardware_ae":
            if not overexposed:
                self._over_streak = 0
                return ExposureAction("none", None, None, "hardware_ae_ok")
            self._over_streak += 1
            self._recovery_streak = 0
            if self._over_streak < RUNTIME_ENTER_FRAMES:
                return ExposureAction("none", None, None, "overexposed_counting")
            target = self._quantize(self._ladder[0])
            self._mode = "suppressed_manual"
            self._current_exposure = target
            self.clear_streaks()
            in_release_cooldown = (
                self._last_release_at is not None and (now - self._last_release_at) < RUNTIME_RELEASE_COOLDOWN_S
            )
            if in_release_cooldown:
                self._ceiling_exposure = BASELINE_EXPOSURE
                self._ceiling_ambient = compute_ambient_proxy(
                    stats.median, BASELINE_EXPOSURE, baseline_exposure=BASELINE_EXPOSURE
                )
                self._ceiling_until = now + RUNTIME_CEILING_HOLD_S
                self._refined_from_ceiling = False
            else:
                self._clear_ceiling()
            return ExposureAction("set_manual", target, CAMERA_AUTO_EXPOSURE_MANUAL, "enter_suppression")

        # Suppressed manual mode
        cur = self._current_exposure
        if cur is None:
            self._mode = "hardware_ae"
            return ExposureAction("none", None, None, "missing_exposure")

        if overexposed:
            self._over_streak += 1
            self._recovery_streak = 0
            if self._over_streak < RUNTIME_ENTER_FRAMES:
                return ExposureAction("none", None, None, "overexposed_counting")
            self._over_streak = 0
            next_exp = self._next_step_down(cur)
            if next_exp is None:
                return ExposureAction("none", None, None, "at_min_exposure")
            was_refined = self._refined_from_ceiling
            self._ceiling_exposure = cur
            self._ceiling_ambient = compute_ambient_proxy(stats.median, cur, baseline_exposure=BASELINE_EXPOSURE)
            self._ceiling_until = now + RUNTIME_CEILING_HOLD_S
            self._refined_from_ceiling = was_refined
            self._current_exposure = next_exp
            return ExposureAction("set_manual", next_exp, CAMERA_AUTO_EXPOSURE_MANUAL, "step_down")

        self._over_streak = 0

        if self._ceiling_exposure is not None and now >= self._ceiling_until:
            self._clear_ceiling()

        unclipped = stats.clip_frac < RUNTIME_RECOVERY_CLIP and stats.max_cell_clip_frac < RUNTIME_RECOVERY_CELL_CLIP
        current_ambient = compute_ambient_proxy(stats.median, cur, baseline_exposure=BASELINE_EXPOSURE)
        dark = stats.median < RUNTIME_RECOVERY_MEDIAN
        release_ready_ambient = (
            cur >= RUNTIME_RELEASE_MIN_EXPOSURE
            and current_ambient is not None
            and current_ambient <= RUNTIME_RELEASE_AMBIENT_MAX
        )

        if not (unclipped and (dark or release_ready_ambient)):
            self._recovery_streak = 0
            return ExposureAction("none", None, None, "suppressed_hold")

        self._recovery_streak += 1
        if self._recovery_streak < RUNTIME_STEP_UP_FRAMES:
            return ExposureAction("none", None, None, "recovery_counting")
        self._recovery_streak = 0

        if (
            self._ceiling_exposure is not None
            and self._ceiling_ambient is not None
            and current_ambient is not None
            and current_ambient < RUNTIME_CEILING_DARKEN_RATIO * self._ceiling_ambient
        ):
            self._clear_ceiling()

        ceiling_active = self._ceiling_exposure is not None and now < self._ceiling_until
        if ceiling_active:
            if not dark:
                return ExposureAction("none", None, None, "ceiling_held")
            assert self._ceiling_exposure is not None
            if not self._refined_from_ceiling and (self._ceiling_exposure - cur) >= RUNTIME_MIN_REFINE_GAP:
                mid = self._quantize((cur + self._ceiling_exposure) / 2.0)
                if cur < mid < self._ceiling_exposure:
                    self._current_exposure = mid
                    self._refined_from_ceiling = True
                    return ExposureAction("set_manual", mid, CAMERA_AUTO_EXPOSURE_MANUAL, "refine_toward_ceiling")
            return ExposureAction("none", None, None, "ceiling_held")

        in_release_cooldown = (
            self._last_release_at is not None and (now - self._last_release_at) < RUNTIME_RELEASE_COOLDOWN_S
        )

        if release_ready_ambient and not in_release_cooldown:
            return self._emit_release(now, "release_normal_ambient")

        if not dark:
            return ExposureAction("none", None, None, "release_cooldown")

        factor = RUNTIME_FAST_STEP_UP_FACTOR if stats.median < RUNTIME_SEVERE_DARK_MEDIAN else RUNTIME_STEP_UP_FACTOR
        next_exp = self._quantize(cur * factor)
        if not in_release_cooldown and next_exp >= RUNTIME_RELEASE_EXPOSURE:
            return self._emit_release(now, "release_high_exposure")

        if next_exp <= cur:
            return ExposureAction("none", None, None, "at_max_exposure")

        self._current_exposure = next_exp
        reason = "step_up_fast" if factor == RUNTIME_FAST_STEP_UP_FACTOR else "step_up"
        return ExposureAction("set_manual", next_exp, CAMERA_AUTO_EXPOSURE_MANUAL, reason)
