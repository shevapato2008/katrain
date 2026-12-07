"""ONNX Runtime inference backend for YOLO v8/v11 stone detection."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from katrain.vision.inference.base import letterbox_preprocess
from katrain.vision.inference.grid19_decode import (
    DEFAULT_LED_SIDE_NORM,
    DEFAULT_STONE_SIDE_NORM,
    decode_grid19_heads,
    is_grid19_meta,
)
from katrain.vision.inference.split_decode import decode_split_heads, is_split_meta
from katrain.vision.stone_detector import Detection

logger = logging.getLogger(__name__)


class OnnxBackend:
    """ONNX Runtime backend for YOLO v8/v11 stone detection models.

    Expects a model sidecar ``{model_stem}.meta.json`` describing input/output
    layout so that pre- and post-processing can be driven generically.
    """

    NMS_IOU_THRESHOLD = 0.5  # agnostic NMS, same as ultralytics default

    def __init__(self) -> None:
        self._session = None  # ort.InferenceSession once loaded
        self._meta: dict[str, Any] = {}
        self._last_scale: float = 1.0
        self._last_x_off: int = 0
        self._last_y_off: int = 0
        self.last_hand_prob: float = 0.0

    # ------------------------------------------------------------------
    # Protocol implementation
    # ------------------------------------------------------------------

    def load(self, model_path: str, meta_path: str | None = None) -> None:
        """Load an ONNX model and its metadata sidecar.

        Args:
            model_path: Path to the ``.onnx`` model file.
            meta_path: Path to the JSON sidecar.  When *None*, the sidecar is
                auto-discovered as ``{model_stem}.meta.json`` next to the model.

        Raises:
            FileNotFoundError: If model or meta file does not exist.
            ValueError: If the meta file cannot be parsed.
        """
        model = Path(model_path)
        if not model.is_file():
            raise FileNotFoundError(f"ONNX model not found: {model}")

        if meta_path is None:
            meta_file = model.with_suffix(".meta.json")
        else:
            meta_file = Path(meta_path)

        if not meta_file.is_file():
            raise FileNotFoundError(
                f"Model metadata sidecar not found: {meta_file}. "
                "Export one with `python -m katrain.vision.tools.export_onnx` or create it manually."
            )

        with open(meta_file, "r") as f:
            self._meta = json.load(f)

        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise ImportError(
                "onnxruntime is required for the ONNX backend. Install with: pip install onnxruntime"
            ) from exc

        logger.info("Loading ONNX model %s (source=%s, imgsz=%d)", model.name, self._meta.get("source"), self.imgsz)

        self._session = ort.InferenceSession(
            str(model),
            providers=["CPUExecutionProvider"],
        )

    def detect(
        self, image: np.ndarray, confidence_threshold: float, iou_threshold: float | None = None
    ) -> list[Detection]:
        """Run detection on a BGR image and return filtered detections.

        Args:
            image: Input image in BGR channel order (OpenCV default).
            confidence_threshold: Minimum class score to keep a detection.
            iou_threshold: Agnostic-NMS IoU override; defaults to NMS_IOU_THRESHOLD when None.

        Returns:
            List of :class:`Detection` objects in the original image coordinate space.
        """
        if self._session is None:
            raise RuntimeError("Model is not loaded. Call load() first.")

        orig_h, orig_w = image.shape[:2]

        # --- pre-process ---
        tensor = self._preprocess(image)

        # --- inference ---
        input_name = self._meta.get("input_name", "images")

        # --- post-process ---
        if is_split_meta(self._meta):
            # Split-head model: request all 6 raw conv tensors, decode on the host.
            outputs = self._session.run(None, {input_name: tensor})
            return self._postprocess_split(outputs, confidence_threshold, iou_threshold)
        if is_grid19_meta(self._meta):
            outputs = self._session.run(None, {input_name: tensor})
            return self._postprocess_grid19(outputs, orig_w, orig_h, confidence_threshold)

        output_name = self._meta.get("output_name", "output0")
        (raw_output,) = self._session.run([output_name], {input_name: tensor})
        return self._postprocess(raw_output, orig_w, orig_h, confidence_threshold, iou_threshold)

    def unload(self) -> None:
        """Release the ONNX Runtime session."""
        self._session = None
        self._meta = {}
        self.last_hand_prob = 0.0

    @property
    def is_loaded(self) -> bool:
        """Whether a model session is currently active."""
        return self._session is not None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @property
    def imgsz(self) -> int:
        return int(self._meta.get("imgsz", 640))

    def _preprocess(self, image: np.ndarray) -> np.ndarray:
        """Letterbox-resize, normalise, and convert a BGR image to an NCHW float32 tensor."""
        size = self.imgsz
        if is_grid19_meta(self._meta) and image.shape[0] == image.shape[1]:
            resized = cv2.resize(image, (size, size), interpolation=cv2.INTER_LINEAR)
            self._last_scale = size / image.shape[1]
            self._last_x_off = 0
            self._last_y_off = 0
        else:
            resized, scale, x_off, y_off = letterbox_preprocess(image, size)
            self._last_scale = scale
            self._last_x_off = x_off
            self._last_y_off = y_off

        # BGR -> RGB when required by the model
        if self._meta.get("input_channel_order", "RGB") == "RGB":
            resized = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)

        # HWC -> CHW
        tensor = resized.transpose(2, 0, 1).astype(np.float32)

        # Normalise
        if self._meta.get("input_normalize", "0-1") == "0-1":
            tensor /= 255.0

        # Add batch dimension -> NCHW
        return tensor[np.newaxis, ...]

    def _postprocess_split(
        self,
        outputs: list[np.ndarray],
        confidence_threshold: float,
        iou_threshold: float | None = None,
    ) -> list[Detection]:
        """Decode split-head raw conv tensors on the host (DFL + anchor + sigmoid + NMS).

        Mirrors :meth:`RknnBackend._postprocess_split`; shared decode lets the
        split path be validated on the dev machine via ONNX Runtime.
        """
        nc = int(self._meta.get("nc", len(self._meta.get("classes", ["black", "white"]))))
        reg_max = int(self._meta.get("reg_max", 16))
        strides = [int(s) for s in self._meta.get("strides", [8, 16, 32])]
        return decode_split_heads(
            outputs,
            nc=nc,
            reg_max=reg_max,
            strides=strides,
            confidence_threshold=confidence_threshold,
            iou_threshold=(iou_threshold if iou_threshold is not None else self.NMS_IOU_THRESHOLD),
            scale=self._last_scale,
            x_off=self._last_x_off,
            y_off=self._last_y_off,
        )

    def _postprocess_grid19(
        self,
        outputs: list[np.ndarray],
        orig_w: int,
        orig_h: int,
        confidence_threshold: float,
    ) -> list[Detection]:
        """Decode Grid19 4-head outputs on the host."""
        led_thr_raw = self._meta.get("led_confidence_threshold")
        detections, hand_prob = decode_grid19_heads(
            outputs,
            orig_w=orig_w,
            orig_h=orig_h,
            confidence_threshold=confidence_threshold,
            grid_size=int(self._meta.get("grid_size", 19)),
            margin_cells=float(self._meta.get("margin_cells", 1.0)),
            stone_side_norm=float(self._meta.get("stone_side_norm", DEFAULT_STONE_SIDE_NORM)),
            led_side_norm=float(self._meta.get("led_side_norm", DEFAULT_LED_SIDE_NORM)),
            led_confidence_threshold=(float(led_thr_raw) if led_thr_raw is not None else None),
        )
        self.last_hand_prob = hand_prob
        return detections

    def _postprocess(
        self,
        raw_output: np.ndarray,
        orig_w: int,
        orig_h: int,
        confidence_threshold: float,
        iou_threshold: float | None = None,
    ) -> list[Detection]:
        """Decode YOLO v8/v11 raw output tensor into :class:`Detection` objects.

        The raw tensor has shape ``(1, num_classes+4, num_detections)``.  After
        transposing to ``(num_detections, num_classes+4)`` each row is::

            [cx, cy, w, h, class0_score, class1_score, ...]

        where ``cx/cy/w/h`` are in *pixel* coordinates relative to ``imgsz``.
        """
        # (1, 4+C, N) -> (N, 4+C)
        predictions = raw_output[0].T

        num_classes = len(self._meta.get("classes", ["black", "white"]))
        boxes_xywh = predictions[:, :4]  # cx, cy, w, h in imgsz pixel space
        class_scores = predictions[:, 4 : 4 + num_classes]

        # Per-detection best class
        class_ids = class_scores.argmax(axis=1)
        confidences = class_scores.max(axis=1)

        # Confidence filter
        mask = confidences >= confidence_threshold
        boxes_xywh = boxes_xywh[mask]
        class_ids = class_ids[mask]
        confidences = confidences[mask]

        if len(boxes_xywh) == 0:
            return []

        # --- NMS via OpenCV (expects top-left x, y, w, h) ---
        # Convert centre-format to top-left-format for cv2.dnn.NMSBoxes
        tl_boxes = boxes_xywh.copy()
        tl_boxes[:, 0] -= tl_boxes[:, 2] / 2  # x_topleft = cx - w/2
        tl_boxes[:, 1] -= tl_boxes[:, 3] / 2  # y_topleft = cy - h/2

        indices = cv2.dnn.NMSBoxes(
            bboxes=tl_boxes.tolist(),
            scores=confidences.tolist(),
            score_threshold=confidence_threshold,
            nms_threshold=(iou_threshold if iou_threshold is not None else self.NMS_IOU_THRESHOLD),
        )

        if len(indices) == 0:
            return []

        # Flatten indices (OpenCV may return column vector or flat list)
        indices = np.asarray(indices).flatten()

        detections: list[Detection] = []
        for idx in indices:
            cx, cy, w, h = boxes_xywh[idx]
            # Map from model space -> original image space via letterbox
            cx_orig = float((cx - self._last_x_off) / self._last_scale)
            cy_orig = float((cy - self._last_y_off) / self._last_scale)
            w_orig = float(w / self._last_scale)
            h_orig = float(h / self._last_scale)

            x1 = cx_orig - w_orig / 2
            y1 = cy_orig - h_orig / 2
            x2 = cx_orig + w_orig / 2
            y2 = cy_orig + h_orig / 2

            detections.append(
                Detection(
                    x_center=cx_orig,
                    y_center=cy_orig,
                    class_id=int(class_ids[idx]),
                    confidence=float(confidences[idx]),
                    bbox=(x1, y1, x2, y2),
                )
            )

        return detections
