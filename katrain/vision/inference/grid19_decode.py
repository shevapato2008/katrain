"""Host-side decode for board-native 19x19 Grid19 pure-CNN models.

A Grid19 model (e.g. ``RepVGG-A0-Grid19@320``) operates directly on rectified
board warps whose layout matches ``BoardConfig(grid_size=19, margin_cells=1.0)``
and emits four small, quantization-friendly output tensors instead of YOLO
anchor grids:

1. ``stone_logits``: ``(1, 3, G, G)`` — per-intersection ``[empty, black, white]`` logits.
2. ``led_logits``:   ``(1, 3, G, G)`` — per-intersection ``[none, led_red, led_green]`` logits.
3. ``stone_offset``: ``(1, 2, G, G)`` — sub-cell ``(dx, dy)`` offset in grid-cell units.
4. ``hand_logits``:  ``(1, 1, G+1, G+1)`` — coarse hand/occlusion presence map.

Because each head predicts at fixed board intersections (no DFL, no multi-scale
anchors, no NMS), host decoding takes milliseconds and eliminates duplicate boxes.
Hand logits are summarised into ``hand_max_prob`` rather than emitted as a
``Detection`` class so downstream 4-class contracts (``black``, ``white``,
``led_red``, ``led_green``) remain unchanged.
"""

from __future__ import annotations

import numpy as np

from katrain.vision.stone_detector import Detection

GRID19_FORMATS = ("rknn_grid19", "onnx_grid19")
DEFAULT_STONE_SIDE_NORM = 53.0 / 1056.0
DEFAULT_LED_SIDE_NORM = 23.725152 / 1056.0


def is_grid19_meta(meta: dict) -> bool:
    """Whether a model metadata sidecar describes a Grid19 model."""
    return meta.get("format") in GRID19_FORMATS


def _softmax_axis0(x: np.ndarray) -> np.ndarray:
    shifted = x - x.max(axis=0, keepdims=True)
    exp = np.exp(shifted)
    return exp / exp.sum(axis=0, keepdims=True)


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -30.0, 30.0)))


def _strip_batch(arr: np.ndarray, name: str, expected_ndim: int) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float32)
    if a.ndim == expected_ndim + 1:
        if a.shape[0] != 1:
            raise ValueError(f"grid19 decode: {name} batch size must be 1, got shape {a.shape}")
        return a[0]
    if a.ndim == expected_ndim:
        return a
    raise ValueError(f"grid19 decode: {name} unexpected ndim {a.ndim} (shape {a.shape})")


def decode_grid19_heads(
    outputs: list[np.ndarray],
    *,
    orig_w: int,
    orig_h: int,
    confidence_threshold: float,
    grid_size: int = 19,
    margin_cells: float = 1.0,
    stone_side_norm: float = DEFAULT_STONE_SIDE_NORM,
    led_side_norm: float = DEFAULT_LED_SIDE_NORM,
    led_confidence_threshold: float | None = None,
) -> tuple[list[Detection], float]:
    """Decode the 4 Grid19 head tensors into :class:`Detection` objects and ``hand_max_prob``.

    Args:
        outputs: ``[stone_logits, led_logits, stone_offset, hand_logits]``.
        orig_w: Original warped image width in pixels.
        orig_h: Original warped image height in pixels.
        confidence_threshold: Minimum stone probability to emit a black/white detection.
        grid_size: Board lattice size (default 19).
        margin_cells: Margin in grid cells around the outer lines (default 1.0).
        stone_side_norm: Synthetic stone box side length normalised by image dimension.
        led_side_norm: Synthetic LED box side length normalised by image dimension.
        led_confidence_threshold: Optional override for LED probability threshold;
            defaults to ``confidence_threshold``.

    Returns:
        ``(detections, hand_max_prob)`` where ``detections`` contains only 4-class
        detections (``0=black, 1=white, 2=led_red, 3=led_green``) in original pixel
        coordinates and ``hand_max_prob`` is the peak sigmoid hand probability.
    """
    if len(outputs) != 4:
        raise ValueError(f"grid19 decode: expected 4 output tensors, got {len(outputs)}")

    g = int(grid_size)
    stone_logits = _strip_batch(outputs[0], "stone_logits", 3)
    led_logits = _strip_batch(outputs[1], "led_logits", 3)
    stone_offset = _strip_batch(outputs[2], "stone_offset", 3)

    hand_raw = np.asarray(outputs[3], dtype=np.float32)
    if hand_raw.ndim == 4:
        if hand_raw.shape[0] != 1:
            raise ValueError(f"grid19 decode: hand_logits batch size must be 1, got shape {hand_raw.shape}")
        hand_logits = hand_raw[0]
    elif hand_raw.ndim in (2, 3):
        hand_logits = hand_raw
    else:
        raise ValueError(f"grid19 decode: hand_logits unexpected shape {hand_raw.shape}")

    if stone_logits.shape != (3, g, g):
        raise ValueError(f"grid19 decode: stone_logits must have shape (3, {g}, {g}), got {stone_logits.shape}")
    if led_logits.shape != (3, g, g):
        raise ValueError(f"grid19 decode: led_logits must have shape (3, {g}, {g}), got {led_logits.shape}")
    if stone_offset.shape != (2, g, g):
        raise ValueError(f"grid19 decode: stone_offset must have shape (2, {g}, {g}), got {stone_offset.shape}")
    if hand_logits.shape not in ((1, g + 1, g + 1), (g + 1, g + 1)):
        raise ValueError(
            f"grid19 decode: hand_logits must have shape (1, {g + 1}, {g + 1}) or ({g + 1}, {g + 1}), "
            f"got {hand_logits.shape}"
        )

    stone_probs = _softmax_axis0(stone_logits)
    led_probs = _softmax_axis0(led_logits)
    hand_prob = _sigmoid(hand_logits)
    hand_max_prob = float(hand_prob.max())

    total_cells = (g - 1) + 2.0 * float(margin_cells)
    half_sx = 0.5 * float(stone_side_norm) * orig_w
    half_sy = 0.5 * float(stone_side_norm) * orig_h
    half_lx = 0.5 * float(led_side_norm) * orig_w
    half_ly = 0.5 * float(led_side_norm) * orig_h

    detections: list[Detection] = []

    # Stones: channel 1 = black (class_id 0), channel 2 = white (class_id 1)
    p_black = stone_probs[1]
    p_white = stone_probs[2]
    stone_conf = np.maximum(p_black, p_white)
    stone_rows, stone_cols = np.where(stone_conf >= confidence_threshold)
    for r, c in zip(stone_rows.tolist(), stone_cols.tolist()):
        pb = float(p_black[r, c])
        pw = float(p_white[r, c])
        if pw > pb:
            cls_id = 1
            conf = pw
        else:
            cls_id = 0
            conf = pb
        dx = float(np.clip(stone_offset[0, r, c], -0.5, 0.5))
        dy = float(np.clip(stone_offset[1, r, c], -0.5, 0.5))
        cx = (margin_cells + c + dx) / total_cells * orig_w
        cy = (margin_cells + r + dy) / total_cells * orig_h
        detections.append(
            Detection(
                x_center=cx,
                y_center=cy,
                class_id=cls_id,
                confidence=conf,
                bbox=(cx - half_sx, cy - half_sy, cx + half_sx, cy + half_sy),
            )
        )

    # LEDs: channel 1 = led_red (class_id 2), channel 2 = led_green (class_id 3)
    led_thr = confidence_threshold if led_confidence_threshold is None else led_confidence_threshold
    p_red = led_probs[1]
    p_green = led_probs[2]
    led_conf = np.maximum(p_red, p_green)
    led_rows, led_cols = np.where(led_conf >= led_thr)
    for r, c in zip(led_rows.tolist(), led_cols.tolist()):
        pr = float(p_red[r, c])
        pg = float(p_green[r, c])
        if pg > pr:
            cls_id = 3
            conf = pg
        else:
            cls_id = 2
            conf = pr
        cx = (margin_cells + c) / total_cells * orig_w
        cy = (margin_cells + r) / total_cells * orig_h
        detections.append(
            Detection(
                x_center=cx,
                y_center=cy,
                class_id=cls_id,
                confidence=conf,
                bbox=(cx - half_lx, cy - half_ly, cx + half_lx, cy + half_ly),
            )
        )

    return detections, hand_max_prob
