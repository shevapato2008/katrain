"""RKNN NPU inference backend for YOLO v8/v11 stone detection.

Uses rknn-toolkit-lite2 to run .rknn models on Rockchip NPU hardware
(RK3576, RK3588, RK3562, etc.).  Requires ``librknnrt.so`` on the system
and the ``rknn-toolkit-lite2`` Python package matching the runtime version.
"""

from __future__ import annotations

import json
import logging
import os
import time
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


class RknnBackend:
    """RKNN NPU backend for YOLO v8/v11 stone detection models.

    Expects a ``.rknn`` model file and a metadata sidecar ``{model_stem}.meta.json``
    describing input/output layout for pre- and post-processing.
    """

    NMS_IOU_THRESHOLD = 0.5  # agnostic NMS, same as ultralytics default

    def __init__(self) -> None:
        self._rknn = None  # RKNNLite instance once loaded
        self._meta: dict[str, Any] = {}
        self._last_scale: float = 1.0
        self._last_x_off: int = 0
        self._last_y_off: int = 0
        self.last_hand_prob: float = 0.0

    # ------------------------------------------------------------------
    # Protocol implementation
    # ------------------------------------------------------------------

    def load(self, model_path: str, meta_path: str | None = None) -> None:
        """Load an RKNN model and its metadata sidecar.

        Args:
            model_path: Path to the ``.rknn`` model file.
            meta_path: Path to the JSON sidecar.  When *None*, the sidecar is
                auto-discovered as ``{model_stem}.meta.json`` next to the model.
        """
        model = Path(model_path)
        if not model.is_file():
            raise FileNotFoundError(f"RKNN model not found: {model}")

        if meta_path is None:
            meta_file = model.with_suffix(".meta.json")
        else:
            meta_file = Path(meta_path)

        if not meta_file.is_file():
            raise FileNotFoundError(
                f"Model metadata sidecar not found: {meta_file}. "
                "Export one with `python -m katrain.vision.tools.export_rknn` or create it manually."
            )

        with open(meta_file, "r") as f:
            self._meta = json.load(f)

        try:
            from rknnlite.api import RKNNLite
        except ImportError as exc:
            raise ImportError(
                "rknn-toolkit-lite2 is required for the RKNN backend. " "Install with: pip install rknn-toolkit-lite2"
            ) from exc

        logger.info("Loading RKNN model %s (source=%s, imgsz=%d)", model.name, self._meta.get("source"), self.imgsz)

        rknn = RKNNLite()
        ret = rknn.load_rknn(str(model))
        if ret != 0:
            raise RuntimeError(f"Failed to load RKNN model: {model} (error code: {ret})")

        # init_runtime() 让 NPU 驱动把**调用线程**的 nice 改成 -19(内核里改,不走 setpriority),
        # 之后这个线程建的线程全部继承。katrain 在主线程上 load ⇒ 视觉循环与推流都以 -19 跑,
        # 标定收尾时把 Chromium 饿住 6–8 s,触屏点击排队(RK3562 实测)。推理不再改它,所以只在这里还原。
        nice_before = os.getpriority(os.PRIO_PROCESS, 0)
        ret = rknn.init_runtime()
        if os.getpriority(os.PRIO_PROCESS, 0) != nice_before:
            try:
                os.setpriority(os.PRIO_PROCESS, 0, nice_before)
            except OSError as exc:
                logger.warning("RKNN init changed thread nice; restoring to %d failed: %s", nice_before, exc)
        if ret != 0:
            rknn.release()
            raise RuntimeError(f"Failed to init RKNN runtime (error code: {ret})")

        self._rknn = rknn
        logger.info("RKNN model loaded successfully")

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
        if self._rknn is None:
            raise RuntimeError("Model is not loaded. Call load() first.")

        orig_h, orig_w = image.shape[:2]

        # --- pre-process ---
        t0 = time.monotonic()
        tensor = self._preprocess(image)

        # --- inference ---
        t1 = time.monotonic()
        outputs = self._rknn.inference(inputs=[tensor])
        t2 = time.monotonic()
        if outputs is None:
            logger.warning("RKNN inference returned None")
            return []

        # --- post-process ---
        if is_split_meta(self._meta):
            # Split-head model: 6 raw conv tensors decoded on the host.
            result = self._postprocess_split(outputs, confidence_threshold, iou_threshold)
        elif is_grid19_meta(self._meta):
            result = self._postprocess_grid19(outputs, orig_w, orig_h, confidence_threshold)
        else:
            result = self._postprocess(outputs[0], orig_w, orig_h, confidence_threshold, iou_threshold)
        # (pre, npu, post) ms of the last call, for the worker's per-frame trace (TRACE_FLAG).
        self.last_timing_ms = ((t1 - t0) * 1000, (t2 - t1) * 1000, (time.monotonic() - t2) * 1000)
        return result

    def unload(self) -> None:
        """Release the RKNN runtime."""
        if self._rknn is not None:
            self._rknn.release()
            self._rknn = None
        self._meta = {}
        self.last_hand_prob = 0.0

    @property
    def is_loaded(self) -> bool:
        """Whether a model is currently loaded."""
        return self._rknn is not None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @property
    def imgsz(self) -> int:
        return int(self._meta.get("imgsz", 640))

    def _preprocess(self, image: np.ndarray) -> np.ndarray:
        """Letterbox-resize and prepare image for RKNN inference.

        RKNN models converted with mean/std normalization baked in expect
        NHWC uint8 input.  Models without baked-in normalization expect the
        same NCHW float32 as the ONNX backend.  Controlled by ``input_format``
        in the metadata sidecar (default: ``nhwc_uint8``).
        """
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

        input_format = self._meta.get("input_format", "nhwc_uint8")

        if input_format == "nchw_float32":
            # Same layout as ONNX: CHW float32 normalized 0-1
            tensor = resized.transpose(2, 0, 1).astype(np.float32)
            if self._meta.get("input_normalize", "0-1") == "0-1":
                tensor /= 255.0
            return tensor[np.newaxis, ...]
        else:
            # Default RKNN layout: NHWC uint8 (normalization baked into model).
            # `resized` already comes out of cv2 as contiguous uint8, so the old
            # unconditional .astype(np.uint8) was copying 1.2MB per frame for nothing.
            tensor = resized[np.newaxis, ...]
            if tensor.dtype != np.uint8:
                tensor = tensor.astype(np.uint8)
            return np.ascontiguousarray(tensor)

    def _postprocess_split(
        self,
        outputs: list[np.ndarray],
        confidence_threshold: float,
        iou_threshold: float | None = None,
    ) -> list[Detection]:
        """Decode split-head raw conv tensors on the host (DFL + anchor + sigmoid + NMS).

        Used for models exported with :mod:`katrain.vision.tools.export_onnx_split`,
        whose metadata carries ``nc``/``reg_max``/``strides`` for the host decode.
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

        Same decoding as :class:`OnnxBackend` -- raw tensor shape
        ``(1, num_classes+4, num_detections)``.  Each detection row after
        transposing to ``(num_detections, num_classes+4)`` is::

            [cx, cy, w, h, class0_score, class1_score, ...]

        where ``cx/cy/w/h`` are in *pixel* coordinates relative to ``imgsz``.
        """
        # Ensure float32 for consistent math (RKNN may return FP16)
        raw_output = raw_output.astype(np.float32)

        # (1, 4+C, N) -> (N, 4+C)
        if raw_output.ndim == 3:
            predictions = raw_output[0].T
        else:
            predictions = raw_output.T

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
