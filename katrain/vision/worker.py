"""Vision worker process — runs camera capture, inference, and sync in isolation.

On SBC this runs as a separate process to isolate vision memory from
FastAPI/Chromium. On dev machines an in-process adapter is used instead
(see worker_inprocess.py).

Architecture:
  - CameraManager: background thread continuously reads camera, holds latest frame
  - Preview thread: reads latest frame at high FPS, encodes JPEG → preview_queue
  - Processing thread (main loop): reads latest frame, runs board finder + YOLO,
    sends sync events — completely independent of preview
"""

from __future__ import annotations

import copy
import logging
import multiprocessing as mp
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from multiprocessing import Queue
from typing import Any

import cv2
import numpy as np

from katrain.vision.auto_exposure import meter_brightness
from katrain.vision.board_state import BLACK, EMPTY, WHITE, BoardStateExtractor
from katrain.vision.camera import CameraManager
from katrain.vision.config import BoardConfig, CameraConfig
from katrain.vision.enhance import enhance_for_inference
from katrain.vision.gating import (
    HintObservationGate,
    build_move_conflict_event,
    compute_unvoted_veto_cells,
    emit_diag_log,
    filter_promoter_candidates,
    log_ambiguous_confirmation,
    mean_detection_confidence,
    merge_claimed_ignore_cells,
    move_event,
    read_camera_frame,
    record_diag_frame,
    should_detect_moves,
    should_feed_sync,
    should_feed_sync_frame,
    should_recover_sync_while_paused,
    should_suppress_pending_illegal_change,
    should_suppress_same_frame_illegal_change,
)
from katrain.vision.ipc import CommandType, ConfirmedMove, WorkerCommand, WorkerStatus
from katrain.vision.motion_filter import MotionFilter
from katrain.vision.motion_roi import MotionRoiMaskCache
from katrain.vision.move_detector import (
    AmbiguousPromoter,
    DISRUPTION_THRESHOLD,
    MoveDetector,
    PendingConfidencePeak,
    SUSPECT_CONFIDENCE_BONUS,
)
from katrain.vision.sync import SyncEventType, SyncState, SyncStateMachine, candidate_capture_exempt_cells
from katrain.vision.temporal import FrameAverager

logger = logging.getLogger(__name__)

# Preview frame settings
PREVIEW_SIZE = 480
PREVIEW_FPS = 15
JPEG_QUALITY = 60
# An unanswered low-confidence move prompt re-fires (MoveDetector no longer advances its
# baseline at confirm time), so re-emission of the ambiguous_stone event is rate-limited.
AMBIG_REPROMPT_FRAMES = 40
_STICKY_FAILURE_REASONS = frozenset({"board_lost", "degraded", "exposure", "camera_dropout"})


@dataclass
class ProcessingOverlay:
    """Shared state between processing thread and preview thread."""

    board_corners: list[tuple[int, int]] | None = None  # 4 corners in raw frame coords
    detections: list | None = None  # YOLO Detection results
    warped_size: tuple[int, int] | None = None  # (w, h) of warped board
    transform_matrix: np.ndarray | None = None  # perspective transform M
    timing: dict[str, float] = field(default_factory=dict)  # ms timings


def _run_worker(
    cmd_queue: Queue,
    event_queue: Queue,
    status_queue: Queue,
    preview_queue: Queue,
    config: dict[str, Any],
) -> None:
    """Entry point for the worker process. Runs the main loop until SHUTDOWN."""
    logging.basicConfig(level=logging.INFO, format="[vision-worker] %(levelname)s %(message)s")
    w = _VisionWorkerLoop(cmd_queue, event_queue, status_queue, preview_queue, config)
    w.run()


class _VisionWorkerLoop:
    """Internal class encapsulating the worker main loop."""

    def __init__(
        self,
        cmd_queue: Queue,
        event_queue: Queue,
        status_queue: Queue,
        preview_queue: Queue,
        config: dict[str, Any],
    ):
        self._cmd_queue = cmd_queue
        self._event_queue = event_queue
        self._status_queue = status_queue
        self._preview_queue = preview_queue
        self._config = config

        self._running = False
        self._viewer_active = False
        self._game_over = False
        self._bound = False
        self._monitor = False
        self._paused = False
        self._move_armed = False

        # Initialise components
        board_config = BoardConfig()
        camera_config = CameraConfig()

        self._camera = CameraManager(
            device_id=config.get("camera_device", 0),
            width=config.get("camera_width", 1280),
            height=config.get("camera_height", 720),
            warmup_seconds=config.get("camera_warmup_seconds", 2.0),
        )
        self._motion_filter = MotionFilter(pixel_diff_threshold=13, illumination_invariant=True)
        self._motion_mask_cache = MotionRoiMaskCache()
        self._last_motion_log: float | None = None
        self._last_motion_at: float | None = None
        self._last_motion_roi_ratio: float | None = None
        self._last_motion_full_ratio: float | None = None
        self._state_extractor = BoardStateExtractor(board_config)
        # Static-scene rolling average (weak-light noise ~4.7x down at n=8); reset on
        # motion / transform change / session reset so scene changes never ghost.
        self._averager = FrameAverager(config.get("frame_average", 8))
        self._last_bstats = None
        self._move_detector = MoveDetector(
            consistency_frames=config.get("move_confirm_frames", 3),
            miss_grace=config.get("move_miss_grace", 2),
        )
        # Sub-add promotion: a real stone stuck below the add threshold (hysteresis gives
        # it no path onto the board) persists frame after frame — promote it to an
        # ambiguous_stone confirmation prompt instead of silently ignoring it forever.
        self._promoter = AmbiguousPromoter(promote_frames=config.get("ambiguous_promote_frames", 12))
        self._sync = SyncStateMachine()

        self._paused = False
        self._hint_gate = HintObservationGate()
        self._last_hint_status = (None, False)
        self._lit_points: set[tuple[int, int]] = set()
        self._masked_lit_points: set[tuple[int, int]] = set()
        self._expected_np: np.ndarray | None = None
        self._expected_node_id: int | None = None
        self._expected_color: int | None = None
        self._ambiguous_confidence = self._config.get("ambiguous_confidence", 0.65)
        # Confidence-adaptive confirmation: a stone we can already see clearly does not
        # need the full frame count. Defaults mirror VisionServiceConfig; keep them in
        # step with it (the literal here is the fallback when a caller builds a worker
        # config by hand, e.g. tests and the CLI path).
        self._fast_confirm_frames = int(self._config.get("move_confirm_fast_frames", 3))
        self._fast_confirm_confidence = float(self._config.get("move_confirm_fast_confidence", 0.70))
        self._prev_conf_map: dict = {}  # previous frame's cell confidences (flicker tolerance)
        self._prev_color_conf_map: dict[tuple[int, int, int], float] = {}
        self._conf_peak = PendingConfidencePeak()  # ambiguous gate uses the window peak, not one frame
        self._ambig_last_emit: dict = {}  # cell -> frame_count of last ambiguous prompt (cooldown)
        self._suppressed_pending_illegal: set[tuple[int, int, int]] = set()
        self._active_conflict_id: str | None = None
        self._active_conflict_candidates: tuple[tuple[int, int, int], ...] = ()
        self._last_camera_identity: tuple[int, int] | None = None
        self._last_camera_stream_generation: int = 0
        self._last_camera_frame_seq: int = 0
        self._last_camera_frame_ts: float = 0.0
        self._frame_usable: bool = False
        self._frame_unusable_reason: str = ""
        self._diag_ring: deque = deque(maxlen=10)

        # Inference backend — lazy import so the heavy deps only load in the worker process
        self._detector = None
        self._board_finder = None

        self._last_status_time = 0.0
        self._last_detected_board: list[list[int]] | None = None
        self._last_published_status_key: tuple[bool, str, bool] | None = None
        self._board_locked = False  # When True, reuse locked transform instead of re-detecting
        self._consecutive_failures = 0  # Track detection failures for auto-unlock
        self._prev_observed_board: np.ndarray | None = None  # For temporal smoothing
        self._last_stable_board: np.ndarray | None = None
        # Counts board OBSERVATIONS (a frame that produced a stable board), not camera
        # reads or loop iterations. Stamped onto both the published status and every
        # ConfirmedMove so a consumer can tell whether a board reading is newer than the
        # confirmation it is being used to judge.
        self._observation_seq = 0
        self._binding_epoch = 0
        self._expected_revision = 0
        self._authority_versioned = True
        self._frame_count = 0  # Throttle for per-gate debug logging

    def _reset_motion_region(self) -> None:
        """Discard motion history whenever the BoardFinder coordinate region changes."""
        self._motion_mask_cache.invalidate()
        self._motion_filter.reset()

    def _motion_mask(self, frame: np.ndarray) -> np.ndarray | None:
        """Return a raw-frame board mask only while an uncalibrated pose is locked."""
        if not self._board_locked or self._board_finder is None:
            return None
        camera_config = getattr(self._board_finder, "camera_config", None)
        if camera_config is not None and getattr(camera_config, "is_calibrated", False):
            return None
        corners = getattr(self._board_finder, "pre_corner_point", None)
        if corners is None or len(corners) != 4:
            return None
        return self._motion_mask_cache.get(frame.shape, corners, (None, None))

    def _motion_diagnostic(self) -> str:
        """Format the latest region and full-frame motion ratios for periodic logs."""
        full = "N/A" if self._last_motion_full_ratio is None else f"{self._last_motion_full_ratio:.3f}"
        if self._last_motion_roi_ratio is None:
            return f"full:N/A/full:{full}"
        return f"roi:{self._last_motion_roi_ratio:.3f}/full:{full}"

    def _motion_is_stable(self, frame: np.ndarray) -> bool:
        """Apply hybrid motion gating and reset averaging while the scene changes."""
        stable, roi_ratio, full_ratio = self._motion_filter.is_stable_with_regions(frame, self._motion_mask(frame))
        self._last_motion_roi_ratio = roi_ratio
        self._last_motion_full_ratio = full_ratio
        if stable:
            return True

        self._averager.reset()
        now = time.monotonic()
        self._last_motion_at = now
        if self._last_motion_log is None or now - self._last_motion_log >= 5.0:
            logger.info("motion rejected: %s", self._motion_diagnostic())
            self._last_motion_log = now
        return False

    def _init_inference(self) -> None:
        """Load inference backend and board finder (heavy imports)."""
        from katrain.vision.board_finder import BoardFinder
        from katrain.vision.stone_detector import StoneDetector

        backend = self._config.get("backend", "onnx")
        model_path = self._config.get("model_path", "")
        # Hysteresis (weak-light flicker fix): detector runs at the lower "keep" threshold;
        # board assignment demands the full "add" threshold for newly-occupied cells.
        self._add_threshold = self._config.get("confidence_threshold", 0.5)
        keep = self._config.get("confidence_keep") or max(0.25, self._add_threshold - 0.15)
        self._enhance_mode = self._config.get("enhance", "clahe")

        logger.info("Loading inference backend=%s model=%s", backend, model_path)
        self._detector = StoneDetector(model_path, backend=backend, confidence_threshold=keep)
        self._board_finder = BoardFinder(camera_config=CameraConfig())
        logger.info("Inference backend ready")

    def run(self) -> None:
        """Start preview thread + processing loop, then clean up."""
        self._running = True

        # Open camera
        if not self._camera.open():
            logger.error("Failed to open camera, will keep retrying")

        # Load inference backend
        try:
            self._init_inference()
        except Exception as e:
            logger.error("Failed to load inference backend: %s", e)
            self._running = False
            return

        # Shared overlay state (lock-protected)
        self._overlay = ProcessingOverlay()
        self._overlay_lock = threading.Lock()

        # Start independent preview thread
        preview_thread = threading.Thread(target=self._preview_loop, daemon=True, name="preview")
        preview_thread.start()

        # Main thread runs the processing loop (board detection + YOLO)
        self._processing_loop()

        self._camera.close()
        logger.info("Worker process exiting")

    def _witness_cell_unaveraged(
        self, raw_warped: np.ndarray, row: int, col: int, color: int, *, min_conf: float
    ) -> tuple[bool, float]:
        """Verify on a single unaveraged frame that `(row, col)` holds a stone of `color`."""
        try:
            h, w = raw_warped.shape[:2]
            image = enhance_for_inference(raw_warped.copy(), self._enhance_mode)
            detections = self._detector.detect(image)
            extractor = BoardStateExtractor(self._state_extractor.config, parallax=self._state_extractor.parallax)
            filtered = [d for d in detections if d.confidence >= min_conf]
            color_confs = extractor.cell_color_confidences(filtered, img_w=w, img_h=h)
            conf = float(color_confs.get((row, col, color), 0.0))
            return conf >= min_conf, conf
        except Exception:
            logger.warning("unaveraged cell witness failed", exc_info=True)
            return False, 0.0

    def _processing_loop(self) -> None:
        """Processing loop: board detection + YOLO inference.
        Results written to shared overlay state for preview thread to consume."""
        while self._running:
            self._process_commands()
            if not self.needs_frames():
                self._last_bstats = None
                self._frame_usable = False
                self._frame_unusable_reason = "idle"
                self._last_detected_board = None
                self._maybe_publish_status()
                time.sleep(0.25)
                continue

            frame, camera_seq, camera_ts, stream_generation, _metadata = read_camera_frame(self._camera)
            if frame is not None and camera_seq is not None:
                identity = (int(stream_generation), int(camera_seq))
                if identity == getattr(self, "_last_camera_identity", None):
                    time.sleep(0.01)
                    continue
                self._last_camera_identity = identity
            if frame is not None:
                self._last_camera_stream_generation = int(stream_generation)
                self._last_camera_frame_seq = int(camera_seq) if camera_seq is not None else 0
                self._last_camera_frame_ts = float(camera_ts) if camera_ts is not None else 0.0
            if frame is not None and not self._hint_gate.allows_frame(camera_seq=camera_seq, camera_ts=camera_ts):
                self._frame_usable = False
                self._frame_unusable_reason = "hint_gate"
                self._last_detected_board = None
                self._maybe_publish_status()
                time.sleep(0.01)
                continue
            board_detected = False
            observed_board = None
            mean_confidence = 0.0

            self._frame_count += 1
            stable_ok = False
            if frame is None:
                if self._frame_count % 30 == 0:
                    logger.info("camera read_frame returned None (frame #%d)", self._frame_count)
            else:
                stable_ok = self._motion_is_stable(frame)

            if stable_ok:
                # Board detection + perspective transform
                t0 = time.monotonic()

                if self._board_locked and self._board_finder.last_transform_matrix is not None:
                    # Locked mode: reuse frozen transform, skip re-detection.
                    # Auto-unlock if detection fails repeatedly (board/camera moved).
                    M = self._board_finder.last_transform_matrix
                    warp_w, warp_h = self._board_finder.last_warp_size
                    warped = cv2.warpPerspective(frame, M, (warp_w, warp_h))
                    found = True
                else:
                    warped, found = self._board_finder.find_focus(
                        frame, min_threshold=20, use_clahe=self._config.get("use_clahe", False)
                    )
                board_finder_ms = (time.monotonic() - t0) * 1000

                if found and warped is not None:
                    board_detected = True
                    self._consecutive_failures = 0
                    # Meter the raw warped frame (pre-average, pre-CLAHE) for diagnostic logging.
                    self._last_bstats = meter_brightness(warped)
                    single_frame_unaveraged = isinstance(self._averager, FrameAverager) and self._averager.n <= 1
                    if single_frame_unaveraged:
                        raw_warped = None
                    else:
                        raw_warped = warped.copy()
                        warped = self._averager.add(warped)
                    # Pre-inference enhancement (CLAHE: validated weak-light confidence lift)
                    warped = enhance_for_inference(warped, self._enhance_mode)
                    h, w = warped.shape[:2]

                    # YOLO inference
                    t1 = time.monotonic()
                    detections = self._detector.detect(warped)
                    yolo_ms = (time.monotonic() - t1) * 1000

                    total_ms = board_finder_ms + yolo_ms

                    # Update shared overlay state for preview thread
                    with self._overlay_lock:
                        self._overlay.board_corners = list(self._board_finder.pre_corner_point)
                        self._overlay.detections = detections
                        self._overlay.warped_size = (w, h)
                        self._overlay.transform_matrix = self._board_finder.last_transform_matrix
                        self._overlay.timing = {
                            "board_finder_ms": round(board_finder_ms, 1),
                            "yolo_ms": round(yolo_ms, 1),
                            "total_ms": round(total_ms, 1),
                        }

                    # Board state + move detection
                    masked = None
                    lit = self._masked_lit_points | self._hint_gate.cells
                    if lit:
                        exp = self._expected_np
                        masked = {p for p in lit if exp is None or int(exp[p[0]][p[1]]) == 0}
                    if self._hint_gate.holds_moves:
                        self._hint_gate.observe_stones(
                            self._state_extractor.cell_confidences(detections, img_w=w, img_h=h),
                            self._expected_np,
                            threshold=self._add_threshold,
                        )
                    extractor = self._state_extractor
                    if isinstance(extractor, BoardStateExtractor):
                        observed_board, assignments = extractor.detections_to_board_detailed(
                            detections,
                            img_w=w,
                            img_h=h,
                            occupancy_aware=True,
                            masked_cells=masked,
                            prev_board=self._last_stable_board,
                            add_threshold=self._add_threshold,
                            sticky_board=self._prev_observed_board,
                            expected_board=self._expected_np,
                        )
                        color_conf_map = extractor.cell_color_confidences(detections, img_w=w, img_h=h)
                        conf_map = extractor.cell_confidences_from_color(color_conf_map)
                    else:
                        observed_board = extractor.detections_to_board(
                            detections,
                            img_w=w,
                            img_h=h,
                            occupancy_aware=True,
                            masked_cells=masked,
                            prev_board=self._last_stable_board,
                            add_threshold=self._add_threshold,
                            sticky_board=self._prev_observed_board,
                        )
                        assignments = {}
                        color_conf_map = {}
                        conf_map = extractor.cell_confidences(detections, img_w=w, img_h=h)

                    # Temporal smoothing: require 2-frame agreement per grid position
                    raw_observation = observed_board
                    if self._prev_observed_board is not None and self._last_stable_board is not None:
                        stable_board = np.where(
                            observed_board == self._prev_observed_board,
                            observed_board,
                            self._last_stable_board,
                        )
                        if not np.array_equal(stable_board, self._last_stable_board):
                            self._log_board_delta(self._last_stable_board, stable_board, detections, w, h)
                        self._last_stable_board = stable_board
                    else:
                        self._last_stable_board = observed_board
                    self._prev_observed_board = observed_board
                    observed_board = self._last_stable_board
                    self._prune_suppressed_pending_illegal(observed_board)
                    self._observation_seq += 1

                    mean_confidence = mean_detection_confidence(detections)
                    if self._frame_count % 30 == 0:
                        logger.info(
                            "detection ok: %d stones, mean_conf=%.2f, %s motion=%s board=%.0fms + yolo=%.0fms",
                            len(detections),
                            mean_confidence,
                            self._brightness_log(),
                            self._motion_diagnostic(),
                            board_finder_ms,
                            yolo_ms,
                        )

                    pending_sync_events = []
                    setup_active = self._setup_active()
                    sync_should_run = (
                        not self._hint_gate.holds_moves
                        and should_feed_sync(
                            self._game_active,
                            self._monitor or setup_active,
                            self._paused,
                        )
                        and should_feed_sync_frame(frame is not None, stable_ok)
                    )
                    sync_should_recover_paused = (
                        not self._hint_gate.holds_moves
                        and should_recover_sync_while_paused(
                            self._game_active,
                            self._monitor or setup_active,
                            self._paused,
                            self._sync.state.value,
                        )
                        and should_feed_sync_frame(frame is not None, stable_ok)
                    )
                    exempt_cells: set[tuple[int, int]] = set()
                    md = getattr(self, "_move_detector", None)
                    expected_color = getattr(self, "_expected_color", None)
                    if sync_should_run or sync_should_recover_paused:
                        if self._expected_np is not None and observed_board is not None:
                            cand_cells = [
                                (int(r), int(c), int(observed_board[r, c]))
                                for r, c in zip(*np.where((self._expected_np == EMPTY) & (observed_board != EMPTY)))
                            ]
                            if isinstance(md, MoveDetector):
                                pm = md.leader_for(expected_color)
                                if pm is not None and pm not in cand_cells:
                                    cand_cells.append(pm)
                            if 0 < len(cand_cells) < DISRUPTION_THRESHOLD:
                                exempt_cells = candidate_capture_exempt_cells(
                                    self._expected_np, observed_board, cand_cells
                                )
                    if sync_should_run:
                        pending_sync_events = self._sync.update(
                            observed_board=observed_board,
                            mean_confidence=mean_confidence,
                            board_detected=board_detected,
                            legal_capture_exempt=exempt_cells or None,
                        )
                        if any(evt.type == SyncEventType.SETUP_COMPLETE for evt in pending_sync_events):
                            # Rebase move detection on the freshly converged board so a later
                            # arm doesn't diff against a stale baseline.
                            if md is not None:
                                md.force_sync(observed_board)
                            self._clear_suppressed_pending_illegal()
                    elif sync_should_recover_paused:
                        recover_fn = getattr(self._sync, "recover_while_paused", None)
                        if callable(recover_fn):
                            raw = recover_fn(
                                observed_board=observed_board,
                                mean_confidence=mean_confidence,
                                board_detected=True,
                                legal_capture_exempt=exempt_cells or None,
                            )
                            pending_sync_events = list(raw) if isinstance(raw, (list, tuple)) else []
                    if any(evt.type == SyncEventType.SYNCED for evt in pending_sync_events):
                        self._clear_suppressed_pending_illegal()

                    sync_state_val = self._sync.state.value
                    self._frame_usable = bool(
                        board_detected
                        and not self._paused
                        and stable_ok
                        and sync_state_val not in ("board_lost", "degraded")
                    )
                    if self._frame_usable:
                        self._frame_unusable_reason = ""
                        self._last_detected_board = self._last_stable_board.tolist()
                    elif sync_state_val == "board_lost":
                        self._frame_unusable_reason = "board_lost"
                        self._last_detected_board = None
                    elif sync_state_val == "degraded":
                        self._frame_unusable_reason = "degraded"
                        self._last_detected_board = None
                    elif self._paused:
                        self._frame_unusable_reason = "paused"
                        self._last_detected_board = self._last_stable_board.tolist()
                    delta_count = (
                        int(np.count_nonzero(observed_board != self._expected_np))
                        if observed_board is not None and self._expected_np is not None
                        else 0
                    )
                    diag_ring = getattr(self, "_diag_ring", None)
                    md = getattr(self, "_move_detector", None)
                    expected_color = getattr(self, "_expected_color", None)
                    record_diag_frame(
                        diag_ring,
                        observation_seq=self._observation_seq,
                        stream_generation=getattr(self, "_last_camera_stream_generation", 0),
                        frame_seq=camera_seq,
                        exposure_ok=True,
                        motion_still=stable_ok,
                        delta_count=delta_count,
                        pending_move=md.leader_for(expected_color) if isinstance(md, MoveDetector) else None,
                    )
                    claimed_this_frame: tuple[int, int, int] | None = None
                    ambig_diverted_this_frame: tuple[int, int, int] | None = None
                    active_pending_after: tuple[int, int, int] | None = None
                    md_in_conflict = False

                    # Outer gate = our monitor/armed/paused gate (subsumes develop's `not self._paused`;
                    # should_detect_moves returns False when paused). bound → develop's confidence-gated
                    # game pipeline (ambiguous dialog / ConfirmedMove); monitor (physical tsumego) →
                    # our move_event dict, no ambiguous dialog (the tsumego frontend consumes move_confirmed).
                    if (
                        self._frame_usable
                        and not self._hint_gate.holds_moves
                        and should_detect_moves(
                            self._game_active, self._monitor, self._paused, self._move_armed, sync_state_val
                        )
                        and self._sync.has_confirmed_move is not True
                    ):
                        is_real_md = isinstance(self._move_detector, MoveDetector)
                        is_real_peak = isinstance(self._conf_peak, PendingConfidencePeak)
                        pending_before = (
                            self._move_detector.leader_for(expected_color)
                            if is_real_md
                            else self._move_detector.pending_move
                        )
                        self._conf_peak.observe(pending_before, color_conf_map or conf_map)
                        pending_peak = self._conf_peak.peak_for(pending_before)
                        fast = pending_peak is not None and pending_peak >= self._fast_confirm_confidence
                        candidate_sightings = (
                            self._move_detector.count_for(expected_color) if is_real_md else self._move_detector.count
                        )
                        selected_required_frames = (
                            self._fast_confirm_frames if fast else self._move_detector.consistency_frames
                        )
                        prior_conflict_id = getattr(self, "_active_conflict_id", None)
                        detect_ignore = merge_claimed_ignore_cells(masked, self._sync, monitor=self._monitor)
                        if is_real_md:
                            unvoted_veto = compute_unvoted_veto_cells(
                                raw_observation, observed_board, self._move_detector.prev_board
                            )
                            spill_cells = {cell for cell, a in assignments.items() if a.is_spilled}
                            move_result = self._move_detector.detect_new_move(
                                observed_board,
                                ignore_cells=detect_ignore,
                                required_frames=self._fast_confirm_frames if fast else None,
                                expected_color=expected_color,
                                unvoted_veto_cells=unvoted_veto or None,
                                spill_cells=spill_cells or None,
                            )
                        else:
                            move_result = self._move_detector.detect_new_move(
                                observed_board,
                                ignore_cells=detect_ignore,
                                required_frames=self._fast_confirm_frames if fast else None,
                            )
                        if is_real_md:
                            if move_result is None:
                                conflict_cands = self._move_detector.conflict_candidates
                                if conflict_cands:
                                    if conflict_cands != getattr(self, "_active_conflict_candidates", ()):
                                        self._active_conflict_candidates = conflict_cands
                                        self._active_conflict_id = uuid.uuid4().hex
                                        self._emit_event(
                                            build_move_conflict_event(
                                                self._active_conflict_id,
                                                conflict_cands,
                                                expected_node_id=getattr(self, "_expected_node_id", None),
                                                binding_epoch=getattr(self, "_binding_epoch", 0),
                                                expected_revision=getattr(self, "_expected_revision", 0),
                                                observation_seq=self._observation_seq,
                                            )
                                        )
                                        emit_diag_log(
                                            logger,
                                            "move_conflict",
                                            diag_ring,
                                            conflict_id=self._active_conflict_id,
                                            candidates=conflict_cands,
                                        )
                                        self._maybe_publish_status(force=True)
                                else:
                                    self._active_conflict_candidates = ()
                                    self._active_conflict_id = None
                                    if prior_conflict_id is not None:
                                        self._maybe_publish_status(force=True)
                            else:
                                self._active_conflict_candidates = ()
                                self._active_conflict_id = None
                                if prior_conflict_id is not None:
                                    self._maybe_publish_status(force=True)
                        if move_result is not None:
                            row, col, color = move_result
                            if not self._game_active:
                                # Monitor (physical tsumego/baipu): emit the confirmed move as a dict for
                                # /ws/vision and advance the baseline (develop's MoveDetector no longer
                                # self-advances) so the placed stone isn't re-detected every frame.
                                witness_ok = True
                                should_witness = (
                                    raw_warped is not None
                                    and isinstance(self._averager, FrameAverager)
                                    and self._averager.n > 1
                                    and len(self._averager._frames) > 1
                                )
                                if should_witness:
                                    witness_min_conf = min(
                                        self._add_threshold,
                                        getattr(self, "_keep_threshold", self._add_threshold),
                                    )
                                    witness_ok, witness_conf = self._witness_cell_unaveraged(
                                        raw_warped, row, col, color, min_conf=witness_min_conf
                                    )
                                    if not witness_ok:
                                        logger.info(
                                            "monitor move at (%d,%d) color=%d rejected by unaveraged witness "
                                            "(conf=%.2f < %.2f)",
                                            row,
                                            col,
                                            color,
                                            witness_conf,
                                            witness_min_conf,
                                        )
                                        self._averager.reset()
                                if witness_ok:
                                    logger.info("monitor move confirmed: (%d,%d) color=%d", row, col, color)
                                    self._emit_event(move_event(self._game_active, row, col, color))
                                    self._move_detector.force_sync(observed_board)
                                    claimed_this_frame = (int(row), int(col), int(color))
                                    accept_fn = getattr(self._sync, "accept_monitor_move", None)
                                    if callable(accept_fn):
                                        accept_fn(int(row), int(col), int(color))
                            else:
                                if isinstance(extractor, BoardStateExtractor):
                                    assignment = assignments.get((row, col))
                                    is_spilled = bool(assignment.is_spilled) if assignment is not None else False
                                    prev_cc = getattr(self, "_prev_color_conf_map", {})
                                    conf = color_conf_map.get((row, col, color), prev_cc.get((row, col, color), 0.0))
                                else:
                                    is_spilled = False
                                    conf = conf_map.get((row, col), self._prev_conf_map.get((row, col), 0.0))
                                conf = (
                                    self._conf_peak.gate_confidence(row, col, conf, color=color)
                                    if is_real_peak
                                    else self._conf_peak.gate_confidence(row, col, conf)
                                )
                                ambiguous_gate = self._ambiguous_confidence
                                if self._move_detector.is_suspect(row, col):
                                    ambiguous_gate = min(0.95, ambiguous_gate + SUSPECT_CONFIDENCE_BONUS)
                                ambig_reason = None
                                if is_spilled:
                                    ambig_reason = "spilled"
                                elif conf < ambiguous_gate:
                                    ambig_reason = "low_confidence"
                                if ambig_reason is not None:
                                    ambig_diverted_this_frame = (int(row), int(col), int(color))
                                    self._suppressed_pending_illegal_set().add(ambig_diverted_this_frame)
                                    self._move_detector.charge_carded_confirmation(row, col)
                                    if (
                                        self._frame_count - self._ambig_last_emit.get((row, col), -(10**9))
                                        >= AMBIG_REPROMPT_FRAMES
                                    ):
                                        self._ambig_last_emit[(row, col)] = self._frame_count
                                        log_ambiguous_confirmation(
                                            logger,
                                            row=row,
                                            col=col,
                                            conf=conf,
                                            gate=ambiguous_gate,
                                            required_frames=selected_required_frames,
                                            observed_frames=candidate_sightings + 1,
                                            suspicion=self._move_detector.suspicion_of(row, col),
                                            reason=ambig_reason,
                                        )
                                        self._emit_event(
                                            {
                                                "type": "ambiguous_stone",
                                                "data": {
                                                    "row": int(row),
                                                    "col": int(col),
                                                    "color": int(color),
                                                    "confidence": round(float(conf), 3),
                                                    "unbacked": conf <= 0.0,
                                                    "reason": ambig_reason,
                                                },
                                            }
                                        )
                                        emit_diag_log(
                                            logger,
                                            "ambiguous_stone",
                                            diag_ring,
                                            row=row,
                                            col=col,
                                            color=color,
                                            reason=ambig_reason,
                                        )
                                else:
                                    witness_ok = True
                                    should_witness = (
                                        raw_warped is not None
                                        and isinstance(self._averager, FrameAverager)
                                        and self._averager.n > 1
                                        and len(self._averager._frames) > 1
                                    )
                                    if should_witness:
                                        witness_ok, witness_conf = self._witness_cell_unaveraged(
                                            raw_warped, row, col, color, min_conf=self._add_threshold
                                        )
                                        if not witness_ok:
                                            self._suppressed_pending_illegal_set().add((int(row), int(col), int(color)))
                                            logger.info(
                                                "move at (%d,%d) color=%d rejected by unaveraged witness "
                                                "(conf=%.2f < %.2f)",
                                                row,
                                                col,
                                                color,
                                                witness_conf,
                                                self._add_threshold,
                                            )
                                            self._averager.reset()
                                    if witness_ok:
                                        logger.info(
                                            "move confirmed: (%d,%d) color=%d peak_conf=%.2f "
                                            "required_frames=%d observed_frames=%d suspicion=%d",
                                            row,
                                            col,
                                            color,
                                            conf,
                                            selected_required_frames,
                                            candidate_sightings + 1,
                                            self._move_detector.suspicion_of(row, col),
                                        )
                                        confirmed = ConfirmedMove(
                                            col=col,
                                            row=row,
                                            color=color,
                                            observation_seq=self._observation_seq,
                                            binding_epoch=getattr(self, "_binding_epoch", 0),
                                            expected_revision=getattr(self, "_expected_revision", 0),
                                            expected_node_id=getattr(self, "_expected_node_id", None),
                                            camera_stream_generation=getattr(self, "_last_camera_stream_generation", 0),
                                            camera_frame_seq=getattr(self, "_last_camera_frame_seq", 0),
                                            conflict_id=prior_conflict_id,
                                        )
                                        if (
                                            not self._monitor
                                            and getattr(self, "_authority_versioned", True)
                                            and not self._sync.claim_confirmed_move(confirmed, observed_board)
                                        ):
                                            logger.warning(
                                                "claim_confirmed_move rejected (%d,%d) color=%d obs=%d",
                                                row,
                                                col,
                                                color,
                                                self._observation_seq,
                                            )
                                        else:
                                            self._maybe_publish_status(force=True)
                                            self._emit_event(confirmed)
                                            self._move_detector.force_sync(observed_board)
                                            claimed_this_frame = (row, col, color)
                                            emit_diag_log(
                                                logger,
                                                "move_confirmed",
                                                diag_ring,
                                                row=row,
                                                col=col,
                                                color=color,
                                                observation_seq=self._observation_seq,
                                            )
                        else:
                            pending_after = (
                                self._move_detector.leader_for(expected_color)
                                if is_real_md
                                else self._move_detector.pending_move
                            )
                            if pending_after is not None and pending_after != pending_before:
                                r, c, clr = pending_after
                                # "确认中" chip (PRD §3.2/Q3): first frame of the 3-frame window
                                self._emit_event(
                                    {
                                        "type": "move_pending",
                                        "data": {"row": int(r), "col": int(c), "color": int(clr)},
                                    }
                                )
                        self._prev_conf_map = conf_map
                        self._prev_color_conf_map = color_conf_map
                        active_pending_after = (
                            self._move_detector.leader_for(expected_color)
                            if is_real_md
                            else self._move_detector.pending_move
                        )
                        md_in_conflict = bool(self._move_detector.in_conflict) if is_real_md else False

                        about_to_confirm = (
                            self._move_detector.about_to_confirm_for(expected_color)
                            if is_real_md
                            else self._move_detector.about_to_confirm
                        )
                        if move_result is None and not about_to_confirm:
                            self._promote_stuck_stone(detections, w, h, observed_board, masked)

                    raw_claimed = getattr(self._sync, "_claimed_points", ())
                    claimed_points = raw_claimed if isinstance(raw_claimed, (set, frozenset)) else ()
                    suppressed_pending = self._suppressed_pending_illegal_set()
                    for evt in pending_sync_events:
                        if should_suppress_same_frame_illegal_change(evt.type.value, evt.data, claimed_this_frame):
                            continue
                        if should_suppress_pending_illegal_change(
                            evt.type.value,
                            evt.data,
                            active_leader=active_pending_after,
                            in_conflict=md_in_conflict,
                            claimed_points=claimed_points,
                            ambig_diverted=ambig_diverted_this_frame,
                        ):
                            pos = tuple(int(x) for x in evt.data["positions"][0])
                            if pos not in suppressed_pending:
                                suppressed_pending.add(pos)
                                continue
                        if evt.type in (SyncEventType.ILLEGAL_CHANGE, SyncEventType.BOARD_LOST):
                            emit_diag_log(logger, evt.type.value, diag_ring, data=evt.data)
                        self._emit_event(
                            {
                                "type": evt.type.value,
                                "data": evt.data,
                                "binding_epoch": getattr(self, "_binding_epoch", 0),
                                "expected_revision": getattr(self, "_expected_revision", 0),
                            }
                        )
                else:
                    # Board not found
                    self._frame_usable = False
                    self._frame_unusable_reason = "board_lost"
                    self._last_detected_board = None
                    self._consecutive_failures += 1
                    if self._frame_count % 30 == 0:
                        logger.info(
                            "board finder failed (frame #%d, board_finder_ms=%.0f, consecutive_failures=%d)",
                            self._frame_count,
                            board_finder_ms,
                            self._consecutive_failures,
                        )

                    # Auto-unlock if locked but detection fails 10+ times
                    # (camera or board moved out of locked position)
                    if self._board_locked and self._consecutive_failures >= 10:
                        logger.info("Auto-unlocking board (detection failed %d times)", self._consecutive_failures)
                        self._board_locked = False
                        self._board_finder.is_first = True
                        self._consecutive_failures = 0
                        self._reset_motion_region()
                        self._averager.reset()  # transform will change after re-detection

                    with self._overlay_lock:
                        self._overlay.board_corners = None
                        self._overlay.detections = None
                        self._overlay.warped_size = None
                        self._overlay.transform_matrix = None
                        self._overlay.timing = {
                            "board_finder_ms": round(board_finder_ms, 1),
                        }
            else:
                self._frame_usable = False
                if frame is None:
                    self._frame_unusable_reason = "camera_dropout"
                    self._last_detected_board = None
                else:
                    prev_reason = getattr(self, "_frame_unusable_reason", "")
                    sync_state_val = self._sync.state.value
                    if prev_reason in _STICKY_FAILURE_REASONS:
                        self._frame_unusable_reason = prev_reason
                        self._last_detected_board = None
                    elif sync_state_val in ("board_lost", "degraded"):
                        self._frame_unusable_reason = sync_state_val
                        self._last_detected_board = None
                    elif self._paused:
                        self._frame_unusable_reason = "paused"
                    else:
                        self._frame_unusable_reason = "motion"

            # Sync state machine update when board was not detected/usable
            if (
                not board_detected
                and not self._hint_gate.holds_moves
                and should_feed_sync_frame(frame is not None, stable_ok)
            ):
                setup_active = self._setup_active()
                sync_should_run_lost = should_feed_sync(self._game_active, self._monitor or setup_active, self._paused)
                sync_should_recover_paused_lost = should_recover_sync_while_paused(
                    self._game_active,
                    self._monitor or setup_active,
                    self._paused,
                    self._sync.state.value,
                )
                if sync_should_run_lost or sync_should_recover_paused_lost:
                    events = []
                    if sync_should_run_lost:
                        events = self._sync.update(
                            observed_board=observed_board,
                            mean_confidence=mean_confidence,
                            board_detected=board_detected,
                        )
                        if any(evt.type == SyncEventType.SETUP_COMPLETE for evt in events):
                            # Rebase move detection on the freshly converged board so a later
                            # arm doesn't diff against a stale baseline.
                            self._move_detector.force_sync(observed_board)
                    else:
                        recover_fn = getattr(self._sync, "recover_while_paused", None)
                        if callable(recover_fn):
                            raw = recover_fn(
                                observed_board=None,
                                mean_confidence=mean_confidence,
                                board_detected=False,
                            )
                            events = list(raw) if isinstance(raw, (list, tuple)) else []
                    for evt in events:
                        if evt.type in (SyncEventType.ILLEGAL_CHANGE, SyncEventType.BOARD_LOST):
                            emit_diag_log(logger, evt.type.value, getattr(self, "_diag_ring", None), data=evt.data)
                        self._emit_event(
                            {
                                "type": evt.type.value,
                                "data": evt.data,
                                "binding_epoch": getattr(self, "_binding_epoch", 0),
                                "expected_revision": getattr(self, "_expected_revision", 0),
                            }
                        )

            self._maybe_publish_status()
            # No throttle — processing runs as fast as inference allows

    def _log_board_delta(self, before, after, detections, w: int, h: int) -> None:
        """One INFO line per stable-board change: which cells appeared/vanished and what the
        detector actually saw nearby — turns 'why did my stone drop?' into reading a log line."""
        pts = self._state_extractor.detection_points(detections, img_w=w, img_h=h)
        names = {0: "B", 1: "W", 2: "R", 3: "G"}

        def near(r, c):
            best = None
            for fy, fx, cls, conf in pts:
                d = ((fy - r) ** 2 + (fx - c) ** 2) ** 0.5
                if best is None or d < best[0]:
                    best = (d, cls, conf)
            if best is None or best[0] > 1.0:
                return "none"
            return f"{names.get(best[1], '?')}{best[2]:.2f}@{best[0]:.2f}"

        sym = {1: "B", 2: "W"}
        added = [
            f"({r},{c}){sym.get(int(after[r][c]), '?')}" for r, c in zip(*np.where((before != after) & (after != 0)))
        ]
        removed = [
            f"({r},{c}){sym.get(int(before[r][c]), '?')}~{near(int(r), int(c))}"
            for r, c in zip(*np.where((before != after) & (after == 0)))
        ]
        logger.info("board delta: +%s -%s", added or "[]", removed or "[]")

    def _promote_stuck_stone(self, detections, w: int, h: int, stable_board, masked) -> None:
        """Feed sub-add candidates to the promoter; emit ambiguous_stone on a hit.

        Candidates: highest detection per cell that is below the add threshold, on a
        cell empty in BOTH the stable and expected boards, and not an LED-masked cell."""
        if isinstance(self._move_detector, MoveDetector) and self._move_detector.in_conflict:
            return
        top = self._state_extractor.cell_top(detections, img_w=w, img_h=h)
        candidates = filter_promoter_candidates(
            top,
            add_threshold=self._add_threshold,
            stable_board=stable_board,
            expected_board=self._expected_np,
            masked=masked,
            expected_color=getattr(self, "_expected_color", None),
        )
        hit = self._promoter.step(candidates)
        if hit is None:
            return
        r, c, class_id, conf = hit
        self._emit_event(
            {
                "type": "ambiguous_stone",
                "data": {"row": int(r), "col": int(c), "color": int(class_id) + 1, "confidence": round(float(conf), 3)},
            }
        )
        logger.info("ambiguous promotion: sustained sub-add stone at (%d,%d) conf=%.2f", r, c, conf)

    def _brightness_log(self) -> str:
        if self._last_bstats is None:
            return ""
        return f"bright={self._last_bstats.median:.0f}(clip={self._last_bstats.clip_frac * 100:.1f}%)"

    @property
    def _game_active(self) -> bool:
        return self._bound and not self._game_over

    def _emit_event(self, event) -> None:
        if isinstance(event, dict):
            event = {**event, "binding_epoch": self._binding_epoch if self._game_active else 0}
            if not self._game_active:
                event["sessionless"] = True
        self._event_queue.put(event)

    def _clear_conflict_state(self) -> None:
        self._active_conflict_id = None
        self._active_conflict_candidates = ()

    def _clear_conf_maps(self) -> None:
        self._prev_conf_map = {}
        self._prev_color_conf_map = {}

    def _suppressed_pending_illegal_set(self) -> set[tuple[int, int, int]]:
        suppressed = getattr(self, "_suppressed_pending_illegal", None)
        if suppressed is None:
            suppressed = set()
            self._suppressed_pending_illegal = suppressed
        return suppressed

    def _clear_suppressed_pending_illegal(self) -> None:
        suppressed = getattr(self, "_suppressed_pending_illegal", None)
        if suppressed is not None:
            suppressed.clear()

    def _prune_suppressed_pending_illegal(self, observed_board: np.ndarray | None) -> None:
        if observed_board is None:
            return
        suppressed = getattr(self, "_suppressed_pending_illegal", None)
        if suppressed:
            suppressed.difference_update(
                {cell for cell in suppressed if int(observed_board[cell[0], cell[1]]) != cell[2]}
            )

    def _process_commands(self) -> None:
        """Drain the command queue (non-blocking)."""
        while True:
            try:
                cmd: WorkerCommand = self._cmd_queue.get_nowait()
            except queue.Empty:
                break

            if cmd.action == CommandType.SHUTDOWN:
                self._running = False
            elif cmd.action == CommandType.RELEASE_CONFIRMED_MOVE:
                self._sync.release_confirmed_move(tuple(cmd.data["token"]))
            elif cmd.action == CommandType.BIND:
                self._binding_epoch = int(cmd.data.get("binding_epoch", 0))
                self._expected_revision = 0
                self._authority_versioned = bool(cmd.data.get("authority_versioned", True))
                self._expected_node_id = None
                self._expected_color = None
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._sync.invalidate_confirmed_move()
                self._game_over = False
                self._bound = True
                self._paused = False  # defensive reset against a previous session's leftover pause
                self._frame_usable = False
                self._frame_unusable_reason = ""
                self._last_detected_board = None
                self._sync.bind()
            elif cmd.action == CommandType.UNBIND:
                self._binding_epoch = 0
                self._expected_revision = 0
                self._authority_versioned = True
                self._expected_node_id = None
                self._expected_color = None
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._game_over = False
                self._bound = False
                self._frame_usable = False
                self._frame_unusable_reason = ""
                self._last_detected_board = None
                self._sync = SyncStateMachine()  # Reset
                self._reset_motion_region()
                self._prev_observed_board = None  # drop voting state across sessions (parity
                self._last_stable_board = None  # with worker_inprocess — review M2)
                self._clear_conf_maps()
                self._ambig_last_emit = {}
                self._averager.reset()
                self._promoter.reset()
                self._move_detector.reset_suspicion()  # a new session starts every cell at zero
                self._last_bstats = None
            elif cmd.action == CommandType.CONFIRM_POSE_LOCK:
                self._sync.invalidate_confirmed_move()
                self._board_locked = True
                self._reset_motion_region()
                logger.info("Board pose locked — reusing transform for subsequent frames")
                self._sync.confirm_pose_lock()
                self._averager.reset()  # warp switches to the frozen transform
            elif cmd.action == CommandType.SET_EXPECTED_BOARD:
                epoch = int(cmd.data.get("binding_epoch", 0))
                revision = int(cmd.data.get("expected_revision", 0))
                if epoch and epoch != getattr(self, "_binding_epoch", 0):
                    continue
                if revision and revision < getattr(self, "_expected_revision", 0):
                    continue
                prev_revision = getattr(self, "_expected_revision", 0)
                prev_node_id = getattr(self, "_expected_node_id", None)
                prev_expected_color = getattr(self, "_expected_color", None)
                new_node_id = cmd.data.get("expected_node_id")
                expected_player = cmd.data.get("expected_player")
                if revision and revision != prev_revision:
                    self._sync.invalidate_confirmed_move()
                self._expected_revision = revision
                self._expected_node_id = new_node_id
                self._expected_color = BLACK if expected_player == "B" else WHITE if expected_player == "W" else None
                board = np.array(cmd.data["board"], dtype=int)
                unchanged = self._expected_np is not None and np.array_equal(board, self._expected_np)
                baseline_ok = self._move_detector.prev_board is not None and np.array_equal(
                    self._move_detector.prev_board, board
                )
                force_rearm = bool(cmd.data.get("force_rearm"))
                was_setup = self._sync.state == SyncState.SETUP_IN_PROGRESS or isinstance(
                    getattr(self._sync, "_target_board", None), np.ndarray
                )
                self._sync.set_expected_board(
                    board,
                    expected_node_id=new_node_id,
                    **({"recovery_id": cmd.data["recovery_id"]} if "recovery_id" in cmd.data else {}),
                    **({"force_rearm": True} if force_rearm else {}),
                )
                node_changed = new_node_id is not None and new_node_id != prev_node_id
                rev_changed = bool(revision and revision != prev_revision)
                color_changed = prev_expected_color != self._expected_color
                if (
                    was_setup
                    or node_changed
                    or rev_changed
                    or color_changed
                    or (force_rearm and "recovery_id" not in cmd.data)
                ):
                    self._move_detector.clear_candidates()
                    if getattr(self, "_conf_peak", None) is not None:
                        self._conf_peak.observe(None, {})
                    self._clear_conflict_state()
                if (
                    was_setup
                    or node_changed
                    or rev_changed
                    or color_changed
                    or force_rearm
                    or not (unchanged and baseline_ok)
                ):
                    self._clear_suppressed_pending_illegal()
                if was_setup or not (unchanged and baseline_ok):
                    self._move_detector.force_sync(board)
                    self._expected_np = board
                self._maybe_publish_status(force=True)
                # else: analysis-stream repeat (game_updates arrive every ~0.25s while the
                # engine streams) with a clean baseline. force_syncing on every repeat reset
                # the confirmation counter faster than it could ever reach
                # move_confirm_frames — the "first move never registers" killer. A repeat
                # with a POLLUTED baseline (prev_board != expected: a confirmed move was
                # rejected downstream) still force_syncs — that is the poller's re-arm.
            elif cmd.action == CommandType.RESAMPLE_CONFLICT:
                self._averager.reset()
                self._prev_observed_board = None
                self._clear_conf_maps()
                self._move_detector.clear_candidates()
                if getattr(self, "_conf_peak", None) is not None:
                    self._conf_peak.observe(None, {})
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._maybe_publish_status(force=True)
            elif cmd.action == CommandType.ENTER_SETUP_MODE:
                target = np.array(cmd.data["target_board"], dtype=int)
                self._expected_node_id = None
                self._expected_color = None
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._sync.enter_setup_mode(target, setup_id=cmd.data.get("setup_id"))
            elif cmd.action == CommandType.RESET_SYNC:
                self._sync.invalidate_confirmed_move()
                self._board_locked = False
                self._board_finder.is_first = True  # Reset corner baseline
                self._reset_motion_region()
                expected = cmd.data.get("expected") if cmd.data else None
                if expected is not None:
                    # Trust-digital recovery (resync): sync compares against the digital
                    # board again, while the move detector baselines to the UNION of digital
                    # and the last physical read — so a leftover (undo/capture not lifted) or
                    # a glare-washed digital stone is already in the baseline and does NOT
                    # re-fire as a "new move" when detection resumes.
                    exp = np.array(expected, dtype=int)
                    self._sync.reset(exp)
                    base = exp
                    if self._last_stable_board is not None:
                        base = np.where(exp != EMPTY, exp, self._last_stable_board)
                    self._move_detector.force_sync(base)
                    self._expected_np = exp
                else:
                    self._sync.reset()
                    if self._last_stable_board is not None:
                        # "Ignore/reset = accept the physical board as baseline": adopt it in
                        # the move detector too, or the ignored stone re-confirms immediately.
                        self._move_detector.force_sync(self._last_stable_board)
                self._clear_conf_maps()
                if getattr(self, "_conf_peak", None) is not None:
                    self._conf_peak.observe(None, {})
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._ambig_last_emit = {}
                self._averager.reset()
                self._promoter.reset()  # declined ambiguous prompt resets sync — don't re-fire
                self._frame_usable = False
                self._frame_unusable_reason = ""
            elif cmd.action == CommandType.SET_VIEWER_ACTIVE:
                self._viewer_active = cmd.data.get("active", False)
            elif cmd.action == CommandType.SET_MONITOR:
                active = cmd.data.get("active", False)
                if active != self._monitor:
                    self._sync.invalidate_confirmed_move()
                self._monitor = active
                if not self._monitor and not self._game_active:
                    self._sync = SyncStateMachine()  # Reset (mirror UNBIND)
                    self._move_armed = False
                    self._expected_node_id = None
                    self._expected_color = None
                    self._frame_usable = False
                    self._frame_unusable_reason = ""
                    self._last_detected_board = None
                    self._clear_conflict_state()
                    self._clear_suppressed_pending_illegal()
            elif cmd.action == CommandType.SET_PAUSED:
                self._paused = cmd.data.get("paused", False)
            elif cmd.action == CommandType.SET_MOVE_ARMED:
                self._move_armed = cmd.data.get("armed", False)
            elif cmd.action == CommandType.SET_GAME_OVER:
                if int(cmd.data.get("binding_epoch", 0)) != self._binding_epoch:
                    continue
                self._game_over = bool(cmd.data.get("ended", False))
                if self._game_over:
                    self._sync.invalidate_confirmed_move()
                    if self._expected_np is not None:
                        self._move_detector.force_sync(self._expected_np)
                    else:
                        self._move_detector.reset_suspicion()
                    self._prev_observed_board = None
                    self._frame_usable = False
                    self._frame_unusable_reason = ""
                    self._last_detected_board = None
                    self._clear_conf_maps()
                    if getattr(self, "_conf_peak", None) is not None:
                        self._conf_peak.observe(None, {})
                    self._clear_conflict_state()
                    self._clear_suppressed_pending_illegal()
                    self._ambig_last_emit = {}
                    self._averager.reset()
                    self._promoter.reset()
            elif cmd.action == CommandType.PAUSE_DETECTION:
                self._paused = True
            elif cmd.action == CommandType.RESUME_DETECTION:
                self._paused = False
            elif cmd.action == CommandType.BEGIN_HINT_LIGHTING:
                if (
                    self._game_active
                    and not self._paused
                    and self._expected_np is not None
                    and not self._sync.has_confirmed_move
                    and (
                        self._move_detector.leader_for(getattr(self, "_expected_color", None)) is None
                        if isinstance(self._move_detector, MoveDetector)
                        else self._move_detector.pending_move is None
                    )
                    and cmd.data["binding_epoch"] == self._binding_epoch
                ):
                    self._hint_gate.begin(
                        cmd.data["token"], {tuple(p) for p in cmd.data["points"]}, started_at=cmd.data["started_at"]
                    )
            elif cmd.action == CommandType.FINISH_HINT_LIGHTING:
                if self._hint_gate.finish(cmd.data["token"], shown_at=cmd.data["shown_at"], dark=cmd.data["dark"]):
                    self._averager.reset()
                    self._prev_observed_board = self._last_stable_board = self._last_detected_board = None
                    self._frame_usable = False
                    self._frame_unusable_reason = ""
                    self._clear_conf_maps()
                    self._clear_conflict_state()
                    self._clear_suppressed_pending_illegal()
                    if getattr(self, "_conf_peak", None) is not None:
                        self._conf_peak.observe(None, {})
                    self._ambig_last_emit.clear()
                    self._promoter.reset()
                    if self._expected_np is not None:
                        self._move_detector.force_sync(self._expected_np)
            elif cmd.action == CommandType.SET_LIT_POINTS:
                self._lit_points = {tuple(p) for p in cmd.data.get("points", [])}
                self._masked_lit_points = {tuple(p) for p in cmd.data.get("mask_points", cmd.data.get("points", []))}

    def _draw_overlays(self, frame: np.ndarray, overlay: ProcessingOverlay) -> None:
        """Draw detection results and timing info on the raw camera frame."""
        h, w = frame.shape[:2]

        # 1. Board boundary (green quadrilateral)
        if overlay.board_corners:
            corners = np.array(overlay.board_corners, dtype=np.int32)
            cv2.polylines(frame, [corners.reshape((-1, 1, 2))], True, (0, 255, 0), 2)

        # 2. Stones back-projected from warped coords to raw frame
        if overlay.detections and overlay.transform_matrix is not None and overlay.warped_size:
            try:
                M_inv = np.linalg.inv(overlay.transform_matrix)
            except np.linalg.LinAlgError:
                M_inv = None
            if M_inv is not None:
                for det in overlay.detections:
                    pt = np.float32([[det.x_center, det.y_center]]).reshape(-1, 1, 2)
                    orig_pt = cv2.perspectiveTransform(pt, M_inv)
                    ox, oy = int(orig_pt[0, 0, 0]), int(orig_pt[0, 0, 1])
                    color = (0, 0, 0) if det.class_id == 0 else (255, 255, 255)
                    cv2.circle(frame, (ox, oy), 8, color, -1)
                    cv2.circle(frame, (ox, oy), 8, (0, 255, 0), 1)
                    label = f"{det.confidence:.2f}"
                    cv2.putText(
                        frame,
                        label,
                        (ox + 10, oy - 5),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.4,
                        (0, 255, 0),
                        1,
                        cv2.LINE_AA,
                    )

        # 3. Timing info (bottom-left with black background)
        if overlay.timing:
            lines = [
                f"Board: {overlay.timing.get('board_finder_ms', 0):.0f}ms",
                f"YOLO:  {overlay.timing.get('yolo_ms', 0):.0f}ms",
                f"Total: {overlay.timing.get('total_ms', 0):.0f}ms",
            ]
            y_base = h - 20
            for line in reversed(lines):
                (tw, th), _ = cv2.getTextSize(line, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
                cv2.rectangle(frame, (5, y_base - th - 4), (15 + tw, y_base + 4), (0, 0, 0), -1)
                cv2.putText(frame, line, (10, y_base), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 1)
                y_base -= th + 10

    @staticmethod
    def _resize_for_preview(frame: np.ndarray) -> np.ndarray:
        """Resize frame to PREVIEW_SIZE, preserving aspect ratio with letterboxing."""
        h, w = frame.shape[:2]
        scale = PREVIEW_SIZE / max(h, w)
        new_w, new_h = int(w * scale), int(h * scale)
        resized = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        preview = np.zeros((PREVIEW_SIZE, PREVIEW_SIZE, 3), dtype=np.uint8)
        y_off, x_off = (PREVIEW_SIZE - new_h) // 2, (PREVIEW_SIZE - new_w) // 2
        preview[y_off : y_off + new_h, x_off : x_off + new_w] = resized
        return preview

    def _preview_loop(self) -> None:
        """Independent preview thread: reads latest camera frame, overlays
        detection results, encodes JPEG at high FPS."""
        interval = 1.0 / PREVIEW_FPS
        while self._running:
            if not self._viewer_active:
                time.sleep(0.1)
                continue

            frame = self._camera.read_frame()
            if frame is None:
                time.sleep(0.05)
                continue

            # Read overlay data (non-blocking snapshot)
            with self._overlay_lock:
                overlay = copy.copy(self._overlay)

            # Draw overlays on a copy of the raw frame
            display = frame.copy()
            self._draw_overlays(display, overlay)

            # Resize and encode
            preview = self._resize_for_preview(display)
            _, jpeg = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])

            # Overwrite semantics: drain old frame, put new one
            try:
                self._preview_queue.get_nowait()
            except queue.Empty:
                pass
            self._preview_queue.put(jpeg.tobytes())

            time.sleep(interval)

    def _setup_active(self) -> bool:
        return bool(
            self._sync.state == SyncState.SETUP_IN_PROGRESS
            or isinstance(getattr(self._sync, "_target_board", None), np.ndarray)
        )

    def needs_frames(self) -> bool:
        return bool(
            (self._bound and not self._game_over) or self._monitor or self._viewer_active or self._setup_active()
        )

    def _maybe_publish_status(self, *, force: bool = False) -> None:
        """Publish status to main process every ~1 second (or immediately when forced)."""
        if (
            getattr(self, "_status_queue", None) is None
            or getattr(self, "_hint_gate", None) is None
            or getattr(self, "_camera", None) is None
        ):
            return
        now = time.monotonic()
        hint_status = self._hint_gate.status_with_motion(getattr(self, "_last_motion_at", None))
        frame_usable = bool(getattr(self, "_frame_usable", False))
        frame_unusable_reason = str(getattr(self, "_frame_unusable_reason", "") or "")
        last_detected_board = getattr(self, "_last_detected_board", None)
        status_key = (frame_usable, frame_unusable_reason, last_detected_board is not None)
        if (
            not force
            and now - getattr(self, "_last_status_time", 0.0) < 1.0
            and hint_status == getattr(self, "_last_hint_status", (None, False))
            and status_key == getattr(self, "_last_published_status_key", None)
        ):
            return
        self._last_hint_status = hint_status
        self._last_published_status_key = status_key

        status = WorkerStatus(
            camera_status="connected" if self._camera.is_connected else "disconnected",
            pose_lock_status=(
                "locked" if self._sync.state not in (SyncState.UNBOUND, SyncState.CALIBRATING) else "unlocked"
            ),
            sync_state=self._sync.state.value,
            detected_board=last_detected_board,
            last_motion_at=getattr(self, "_last_motion_at", None),
            hint_lighting=hint_status,
            camera_ready=bool(self._camera.is_connected),
            geometry_ready=getattr(self, "_board_finder", None) is not None
            and self._board_finder.last_transform_matrix is not None,
            model_ready=getattr(self, "_detector", None) is not None,
            recognition_ready=bool(self._camera.is_connected and getattr(self, "_detector", None) is not None),
            observation_seq=getattr(self, "_observation_seq", 0),
            frame_demand=self.needs_frames(),
            camera_stream_generation=getattr(self, "_last_camera_stream_generation", 0),
            camera_frame_seq=getattr(self, "_last_camera_frame_seq", 0),
            camera_frame_ts=getattr(self, "_last_camera_frame_ts", 0.0),
            frame_usable=frame_usable,
            frame_unusable_reason=frame_unusable_reason,
            expected_node_id=getattr(self, "_expected_node_id", None),
            conflict_id=getattr(self, "_active_conflict_id", None),
            conflict_candidates=[
                [int(r), int(c), int(clr)] for r, c, clr in getattr(self, "_active_conflict_candidates", ())
            ],
        )

        # Overwrite: drain old, put new
        try:
            self._status_queue.get_nowait()
        except queue.Empty:
            pass
        self._status_queue.put(status)
        self._last_status_time = now


class VisionWorkerProcess:
    """Manages the vision worker subprocess from the main process side."""

    def __init__(self, config: dict[str, Any]):
        self._config = config
        self._process: mp.Process | None = None
        self._cmd_queue: Queue = Queue()
        self._event_queue: Queue = Queue()
        self._status_queue: Queue = Queue()
        self._preview_queue: Queue = Queue(maxsize=1)

    def start(self) -> None:
        """Spawn the worker process."""
        self._process = mp.Process(
            target=_run_worker,
            args=(self._cmd_queue, self._event_queue, self._status_queue, self._preview_queue, self._config),
            daemon=True,
            name="vision-worker",
        )
        self._process.start()
        logger.info("Vision worker process started (pid=%s)", self._process.pid)

    def stop(self) -> None:
        """Send SHUTDOWN command and wait for process to exit."""
        if self._process and self._process.is_alive():
            self.send_command(WorkerCommand(action=CommandType.SHUTDOWN))
            self._process.join(timeout=5)
            if self._process.is_alive():
                logger.warning("Vision worker did not exit cleanly, terminating")
                self._process.terminate()
        self._process = None

    def send_command(self, cmd: WorkerCommand) -> None:
        """Send a command to the worker."""
        self._cmd_queue.put(cmd)

    def get_event(self, timeout: float = 0) -> Any | None:
        """Get next event from worker. Returns None if queue is empty."""
        try:
            return self._event_queue.get(timeout=timeout) if timeout > 0 else self._event_queue.get_nowait()
        except queue.Empty:
            return None

    def get_status(self) -> WorkerStatus | None:
        """Get latest worker status (or None)."""
        status = None
        # Drain to get latest
        while True:
            try:
                status = self._status_queue.get_nowait()
            except queue.Empty:
                break
        return status

    def get_preview_jpeg(self) -> bytes | None:
        """Get latest preview JPEG (or None)."""
        try:
            return self._preview_queue.get_nowait()
        except queue.Empty:
            return None

    @property
    def is_alive(self) -> bool:
        return self._process is not None and self._process.is_alive()
