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


def meter_brightness(warped: np.ndarray, margin_cells: float = 1.0, grid_size: int = 19) -> BrightnessStats:
    """Median-based metering over the grid region of a warped board frame.

    The blank warp margin is stripped (its content is off-board), the region is
    stride-downsampled 4x (statistics only), and the MEDIAN is used so small bright
    spots (glare, lit LEDs) or dark spots (stones) cannot drag the reading the way
    a mean would — the board surface dominates."""
    h, w = warped.shape[:2]
    cells = grid_size - 1 + 2 * margin_cells
    py = int(round(h * margin_cells / cells))
    px = int(round(w * margin_cells / cells))
    inner = warped[py : h - py, px : w - px] if py or px else warped
    small = inner[::4, ::4]
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small
    clip_frac = float((gray >= 250).mean())
    return BrightnessStats(
        median=float(np.median(gray)),
        clip_frac=clip_frac,
        shadow_frac=float((gray <= 10).mean()),
    )
