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
    return whole_min < metrics.whole_median < WHOLE_HARD_MAX_MEDIAN and metrics.whole_clip_frac < WHOLE_HARD_CLIP_MAX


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
        WHOLE_TARGET_LO <= metrics.whole_median <= WHOLE_TARGET_HI and metrics.whole_clip_frac < WHOLE_CLIP_TARGET_MAX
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
