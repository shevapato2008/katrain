"""Deterministic tests for Grid19 host decode, backend dispatch, and bundled assets."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from katrain.vision.board_state import BLACK, EMPTY, WHITE, BoardStateExtractor
from katrain.vision.config import DEFAULT_MARGIN_CELLS, BoardConfig
from katrain.vision.inference.grid19_decode import (
    DEFAULT_LED_SIDE_NORM,
    DEFAULT_STONE_SIDE_NORM,
    decode_grid19_heads,
    is_grid19_meta,
)
from katrain.vision.inference.onnx_backend import OnnxBackend
from katrain.vision.inference.rknn_backend import RknnBackend
from katrain.vision.stone_detector import StoneDetector, dedup_detections


def _blank_grid19_outputs(grid_size: int = 19) -> list[np.ndarray]:
    """Build 4 blank Grid19 tensors: all cells strongly empty/none, zero offset, no hand."""
    stone = np.zeros((1, 3, grid_size, grid_size), dtype=np.float32)
    stone[0, 0, :, :] = 10.0  # empty dominates

    led = np.zeros((1, 3, grid_size, grid_size), dtype=np.float32)
    led[0, 0, :, :] = 10.0  # none dominates

    offset = np.zeros((1, 2, grid_size, grid_size), dtype=np.float32)
    hand = np.full((1, 1, grid_size + 1, grid_size + 1), -10.0, dtype=np.float32)
    return [stone, led, offset, hand]


class TestIsGrid19Meta:
    def test_accepts_rknn_and_onnx_grid19(self):
        assert is_grid19_meta({"format": "rknn_grid19"})
        assert is_grid19_meta({"format": "onnx_grid19"})

    def test_rejects_other_formats(self):
        assert not is_grid19_meta({"format": "rknn_split"})
        assert not is_grid19_meta({"format": "onnx_split"})
        assert not is_grid19_meta({"format": "rknn"})
        assert not is_grid19_meta({})


class TestDecodeGrid19Heads:
    @pytest.mark.parametrize("img_size", [1056, 950])
    def test_exact_round_trip_through_board_state_extractor(self, img_size: int):
        """Decoded stone coords cancel BoardConfig(margin_cells=1.0) with 0.000 grid residual."""
        outputs = _blank_grid19_outputs()
        stone, led, _, _ = outputs

        # Activate corners, edges, and center
        placements = [
            (0, 0, BLACK),
            (0, 18, WHITE),
            (18, 0, WHITE),
            (18, 18, BLACK),
            (0, 9, BLACK),
            (9, 18, WHITE),
            (9, 9, BLACK),
        ]
        for r, c, color in placements:
            stone[0, 0, r, c] = -5.0
            stone[0, color, r, c] = 10.0  # 1=black, 2=white

        # Activate one red LED and one green LED
        led[0, 0, 3, 15] = -5.0
        led[0, 1, 3, 15] = 10.0  # led_red
        led[0, 0, 15, 3] = -5.0
        led[0, 2, 15, 3] = 10.0  # led_green

        dets, hand_prob = decode_grid19_heads(
            outputs,
            orig_w=img_size,
            orig_h=img_size,
            confidence_threshold=0.5,
            grid_size=19,
            margin_cells=DEFAULT_MARGIN_CELLS,
        )

        assert hand_prob < 1e-3
        stone_dets = [d for d in dets if d.class_id in (0, 1)]
        led_dets = [d for d in dets if d.class_id in (2, 3)]
        assert len(stone_dets) == len(placements)
        assert len(led_dets) == 2
        assert {d.class_id for d in led_dets} == {2, 3}

        extractor = BoardStateExtractor(BoardConfig(grid_size=19, margin_cells=DEFAULT_MARGIN_CELLS))
        board, assignments = extractor.detections_to_board_detailed(dets, img_w=img_size, img_h=img_size)
        for r, c, color in placements:
            assert int(board[r, c]) == color
            assert assignments[(r, c)].offset == pytest.approx(0.0, abs=1e-6)
        assert int(np.count_nonzero(board != EMPTY)) == len(placements)

    def test_offset_clamped_to_half_cell(self):
        outputs = _blank_grid19_outputs()
        stone, _, offset, _ = outputs
        stone[0, 0, 9, 9] = -5.0
        stone[0, 1, 9, 9] = 10.0
        offset[0, 0, 9, 9] = 2.5  # should clamp to +0.5
        offset[0, 1, 9, 9] = -3.0  # should clamp to -0.5

        dets, _ = decode_grid19_heads(outputs, orig_w=1056, orig_h=1056, confidence_threshold=0.5)
        assert len(dets) == 1
        d = dets[0]
        # total_cells = 18 + 2*1 = 20
        assert d.x_center == pytest.approx((1.0 + 9 + 0.5) / 20.0 * 1056.0, abs=1e-5)
        assert d.y_center == pytest.approx((1.0 + 9 - 0.5) / 20.0 * 1056.0, abs=1e-5)

        half_s = 0.5 * DEFAULT_STONE_SIDE_NORM * 1056.0
        assert d.bbox == pytest.approx(
            (d.x_center - half_s, d.y_center - half_s, d.x_center + half_s, d.y_center + half_s)
        )

    def test_thresholds_and_separate_led_threshold(self):
        outputs = _blank_grid19_outputs()
        stone, led, _, _ = outputs
        # Softmax([0, 0, -10]) -> empty~0.5, black~0.5
        stone[0, 0, 4, 4] = 0.0
        stone[0, 1, 4, 4] = 0.2  # p_black ~ 0.55
        stone[0, 2, 4, 4] = -10.0

        led[0, 0, 5, 5] = 0.0
        led[0, 1, 5, 5] = -0.4  # p_red ~ 0.40
        led[0, 2, 5, 5] = -10.0

        dets_default, _ = decode_grid19_heads(outputs, orig_w=1056, orig_h=1056, confidence_threshold=0.5)
        assert [(d.class_id, round(d.confidence, 2)) for d in dets_default] == [(0, 0.55)]

        dets_low_led, _ = decode_grid19_heads(
            outputs,
            orig_w=1056,
            orig_h=1056,
            confidence_threshold=0.5,
            led_confidence_threshold=0.35,
        )
        assert sorted(d.class_id for d in dets_low_led) == [0, 2]
        led_det = [d for d in dets_low_led if d.class_id == 2][0]
        half_l = 0.5 * DEFAULT_LED_SIDE_NORM * 1056.0
        assert led_det.bbox[2] - led_det.bbox[0] == pytest.approx(2.0 * half_l, abs=1e-5)

    def test_hand_max_prob_never_emits_class_id_4(self):
        outputs = _blank_grid19_outputs()
        outputs[3][0, 0, 10, 10] = 5.0  # sigmoid(5) ~ 0.9933

        dets, hand_prob = decode_grid19_heads(outputs, orig_w=1056, orig_h=1056, confidence_threshold=0.1)
        assert hand_prob == pytest.approx(1.0 / (1.0 + np.exp(-5.0)), abs=1e-5)
        assert all(d.class_id in (0, 1, 2, 3) for d in dets)
        assert dets == []

        # Also accept 2D (G+1, G+1) hand logits
        outputs_2d = [outputs[0], outputs[1], outputs[2], outputs[3][0, 0]]
        _, hand_prob_2d = decode_grid19_heads(outputs_2d, orig_w=1056, orig_h=1056, confidence_threshold=0.1)
        assert hand_prob_2d == pytest.approx(hand_prob, abs=1e-6)

    @pytest.mark.parametrize(
        "bad_outputs",
        [
            [],  # wrong count
            [np.zeros((1, 3, 19, 19))] * 3,  # only 3
            [
                np.zeros((1, 4, 19, 19)),  # bad stone channels
                np.zeros((1, 3, 19, 19)),
                np.zeros((1, 2, 19, 19)),
                np.zeros((1, 1, 20, 20)),
            ],
            [
                np.zeros((1, 3, 19, 19)),
                np.zeros((1, 2, 19, 19)),  # bad led channels
                np.zeros((1, 2, 19, 19)),
                np.zeros((1, 1, 20, 20)),
            ],
            [
                np.zeros((1, 3, 19, 19)),
                np.zeros((1, 3, 19, 19)),
                np.zeros((1, 2, 18, 18)),  # bad spatial
                np.zeros((1, 1, 20, 20)),
            ],
            [
                np.zeros((1, 3, 19, 19)),
                np.zeros((1, 3, 19, 19)),
                np.zeros((1, 2, 19, 19)),
                np.zeros((1, 1, 19, 19)),  # hand must be G+1 x G+1
            ],
            [
                np.zeros((2, 3, 19, 19)),  # batch != 1
                np.zeros((1, 3, 19, 19)),
                np.zeros((1, 2, 19, 19)),
                np.zeros((1, 1, 20, 20)),
            ],
        ],
    )
    def test_malformed_shapes_raise_value_error(self, bad_outputs):
        with pytest.raises(ValueError):
            decode_grid19_heads(bad_outputs, orig_w=1056, orig_h=1056, confidence_threshold=0.5)


class TestBackendsGrid19Dispatch:
    def _grid19_meta(self, fmt: str) -> dict:
        return {
            "format": fmt,
            "imgsz": 320,
            "input_format": "nhwc_uint8",
            "input_channel_order": "RGB",
            "grid_size": 19,
            "margin_cells": 1.0,
            "stone_side_norm": DEFAULT_STONE_SIDE_NORM,
            "led_side_norm": DEFAULT_LED_SIDE_NORM,
            "classes": ["black", "white", "led_red", "led_green"],
        }

    def test_rknn_backend_grid19_direct_resize_and_timing(self):
        outputs = _blank_grid19_outputs()
        outputs[0][0, 0, 3, 3] = -5.0
        outputs[0][0, 1, 3, 3] = 10.0  # black at (3, 3)
        outputs[3][0, 0, 5, 5] = 4.0  # hand present

        backend = RknnBackend()
        backend._meta = self._grid19_meta("rknn_grid19")
        backend._rknn = MagicMock()
        backend._rknn.inference.return_value = outputs

        img = np.zeros((1056, 1056, 3), dtype=np.uint8)
        with patch("katrain.vision.inference.rknn_backend.letterbox_preprocess") as mock_lb:
            dets = backend.detect(img, confidence_threshold=0.5)
            mock_lb.assert_not_called()

        assert len(dets) == 1
        assert dets[0].class_id == 0
        assert backend._last_x_off == 0
        assert backend._last_y_off == 0
        assert backend._last_scale == pytest.approx(320.0 / 1056.0)
        assert backend.last_hand_prob > 0.98
        assert len(backend.last_timing_ms) == 3
        assert all(t >= 0.0 for t in backend.last_timing_ms)

        # Non-square falls back to letterbox_preprocess
        rect = np.zeros((480, 640, 3), dtype=np.uint8)
        with patch(
            "katrain.vision.inference.rknn_backend.letterbox_preprocess",
            return_value=(np.zeros((320, 320, 3), dtype=np.uint8), 0.5, 0, 40),
        ) as mock_lb:
            backend.detect(rect, confidence_threshold=0.5)
            mock_lb.assert_called_once()

        backend.unload()
        assert backend.last_hand_prob == 0.0

    def test_onnx_backend_grid19_dispatch(self):
        outputs = _blank_grid19_outputs()
        outputs[0][0, 0, 15, 15] = -5.0
        outputs[0][0, 2, 15, 15] = 10.0  # white at (15, 15)
        outputs[3][0, 0, 2, 2] = 3.0

        backend = OnnxBackend()
        backend._meta = self._grid19_meta("onnx_grid19")
        backend._session = MagicMock()
        backend._session.run.return_value = outputs

        img = np.zeros((950, 950, 3), dtype=np.uint8)
        with patch("katrain.vision.inference.onnx_backend.letterbox_preprocess") as mock_lb:
            dets = backend.detect(img, confidence_threshold=0.5)
            mock_lb.assert_not_called()

        backend._session.run.assert_called_once()
        assert backend._session.run.call_args[0][0] is None
        assert len(dets) == 1
        assert dets[0].class_id == 1
        assert backend.last_hand_prob > 0.95

        backend.unload()
        assert backend.last_hand_prob == 0.0

    def test_stone_detector_and_dedup_preserve_adjacent_stones(self):
        """Adjacent stones on neighbouring intersections must not collide in dedup_detections."""
        outputs = _blank_grid19_outputs()
        for r in (0, 1, 9, 10, 17, 18):
            for c in (0, 1, 9, 10, 17, 18):
                outputs[0][0, 0, r, c] = -5.0
                outputs[0][0, 1 if (r + c) % 2 == 0 else 2, r, c] = 10.0

        dets, _ = decode_grid19_heads(outputs, orig_w=1056, orig_h=1056, confidence_threshold=0.5)
        assert len(dets) == 36
        assert len(dedup_detections(dets)) == 36

        # Also wire through StoneDetector with a mocked RknnBackend
        mock_backend = RknnBackend()
        mock_backend._meta = self._grid19_meta("rknn_grid19")
        mock_backend._rknn = MagicMock()
        mock_backend._rknn.inference.return_value = outputs
        mock_backend.load = MagicMock()

        with patch("katrain.vision.inference.create_backend", return_value=mock_backend):
            detector = StoneDetector("dummy.rknn", backend="rknn", confidence_threshold=0.5)
        raw, deduped = detector.detect_observed(np.zeros((1056, 1056, 3), dtype=np.uint8))
        assert len(raw) == 36
        assert len(deduped) == 36


class TestBundledVisionModels:
    MODELS_DIR = Path(__file__).resolve().parents[2] / "katrain" / "vision" / "models"

    def test_repvgg_grid19_320_kl_assets_valid(self):
        rknn = self.MODELS_DIR / "repvgg_grid19_320_kl.rknn"
        meta_path = self.MODELS_DIR / "repvgg_grid19_320_kl.meta.json"
        assert rknn.is_file() and rknn.stat().st_size > 1_000_000
        assert meta_path.is_file()

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert is_grid19_meta(meta)
        assert meta["format"] == "rknn_grid19"
        assert meta["target_platform"] == "rk3562"
        assert meta["imgsz"] == 320
        assert meta["grid_size"] == 19
        assert meta["margin_cells"] == 1.0
        assert meta["classes"] == ["black", "white", "led_red", "led_green"]
        assert meta["quantized"] is True
        assert meta["quantized_algorithm"] == "kl_divergence"

    def test_go4_s_assets_untouched_for_gomoku(self):
        rknn = self.MODELS_DIR / "go4_s.rknn"
        meta_path = self.MODELS_DIR / "go4_s.meta.json"
        assert rknn.is_file() and rknn.stat().st_size > 1_000_000
        assert meta_path.is_file()

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["format"] == "rknn_split"
        assert meta["imgsz"] == 640
        assert meta["classes"] == ["black", "white", "led_red", "led_green"]
