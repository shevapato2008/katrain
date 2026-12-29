"""Board-ROI brightness metering for hardware auto-exposure stabilization and diagnostics.

The median luminance of the warped board's interior grid region is metered while
excluding the off-board warp margin and ignoring small bright spots (glare, lit LEDs)
or dark stones so the board surface dominates.
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


@dataclass
class BrightnessStats:
    median: float  # median gray level of the board region (0-255)
    clip_frac: float  # fraction of pixels >= 250 (blown highlights / glare)
    shadow_frac: float  # fraction of pixels <= 10 (crushed shadows)
    max_cell_clip_frac: float = 0.0  # worst single-cell clip fraction across grid_size x grid_size


def meter_brightness(warped: np.ndarray, margin_cells: float = 1.0, grid_size: int = 19) -> BrightnessStats:
    """Median-based metering over the grid region of a warped board frame.

    The blank warp margin is stripped (its content is off-board), the region is
    stride-downsampled 4x (statistics only), and the MEDIAN is used so small bright
    spots (glare, lit LEDs) or dark spots (stones) cannot drag the reading the way
    a mean would — the board surface dominates. Per-cell highlight clipping is also
    computed over ``grid_size x grid_size`` cells to detect localized glare."""
    h, w = warped.shape[:2]
    cells = grid_size - 1 + 2 * margin_cells
    py = int(round(h * margin_cells / cells))
    px = int(round(w * margin_cells / cells))
    inner = warped[py : h - py, px : w - px] if py or px else warped
    small = inner[::4, ::4]
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    clipped = (gray >= 250).astype(np.uint8)
    clip_frac = float(clipped.mean())
    gh, gw = gray.shape[:2]
    if grid_size > 0 and gh >= grid_size and gw >= grid_size:
        ys = np.rint(np.linspace(0, gh, grid_size + 1)).astype(np.intp)
        xs = np.rint(np.linspace(0, gw, grid_size + 1)).astype(np.intp)
        row_sums = np.add.reduceat(clipped, ys[:-1], axis=0, dtype=np.int32)
        cell_sums = np.add.reduceat(row_sums, xs[:-1], axis=1, dtype=np.int32)
        cell_areas = np.outer(np.diff(ys), np.diff(xs))
        max_cell_clip_frac = float((cell_sums / cell_areas).max())
    else:
        max_cell_clip_frac = clip_frac
    return BrightnessStats(
        median=float(np.median(gray)),
        clip_frac=clip_frac,
        shadow_frac=float((gray <= 10).mean()),
        max_cell_clip_frac=max_cell_clip_frac,
    )


def compute_ambient_proxy(
    board_median: float,
    explicit_exposure: float | None,
    *,
    baseline_exposure: float = 166.0,
) -> float | None:
    """Scale a board median to a baseline exposure so brightness is comparable across manual steps."""
    if explicit_exposure is None:
        return None
    if not (
        np.isfinite(board_median)
        and np.isfinite(explicit_exposure)
        and np.isfinite(baseline_exposure)
        and explicit_exposure > 0.0
        and baseline_exposure > 0.0
    ):
        return None
    return float(board_median) * (float(baseline_exposure) / float(explicit_exposure))
