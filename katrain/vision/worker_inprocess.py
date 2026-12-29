"""In-process vision adapter for development on MacBook.

Same interface as VisionWorkerProcess but runs the pipeline directly
in-thread — no subprocess overhead, easy to debug.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import queue
import shutil
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable

import cv2
import numpy as np

from katrain.vision.auto_exposure import compute_ambient_proxy, meter_brightness
from katrain.vision.board_finder import BoardFinder
from katrain.vision.board_state import BLACK, EMPTY, SUSTAIN_RADIUS, WHITE, BoardStateExtractor
from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON, CameraManager
from katrain.vision.runtime_exposure import BASELINE_EXPOSURE, RuntimeExposureSuppressor, UVC_SETTLE_FRAMES
from katrain.vision.config import DEFAULT_MARGIN_CELLS, BoardConfig, CameraConfig
from katrain.vision.diagnostic_observation import diagnostic_projection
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
from katrain.vision.ipc import (
    CommandType,
    ConfirmedMove,
    LocalWindowObservation,
    ReferenceTargetKey,
    WorkerCommand,
    WorkerStatus,
)
from katrain.vision.led_geometry_calibrator import (
    ROI_CELLS,
    ROI_RADIUS_MIN_PX,
    check_frame_exposure,
    detect_led_centroid,
)
from katrain.vision.motion_filter import MotionFilter
from katrain.vision.motion_roi import MotionRoiMaskCache
from katrain.vision.parallax import ParallaxParams, mount_parallax_for_lock
from katrain.vision.reference_frame import CellSampler, ReferenceFrame, build_sampler, cell_zncc, sample_cell, to_gray
from katrain.vision.move_detector import (
    AmbiguousPromoter,
    DISRUPTION_THRESHOLD,
    MoveDetector,
    PendingConfidencePeak,
    SUSPECT_CONFIDENCE_BONUS,
)
from katrain.vision.stone_detector import StoneDetector
from katrain.vision.temporal import FrameAverager
from katrain.vision.warp import adjust_M_for_resolution, warp_with_margin
from katrain.vision.sync import SyncEventType, SyncState, SyncStateMachine, candidate_capture_exempt_cells

logger = logging.getLogger(__name__)

# 960px @ q75: the browser displays the debug preview at ~1000px wide, so a 480px/q60
# stream upscales into visible mush — including the overlay boxes/labels drawn on it.
# Mac dev path only (the SBC worker.py preview keeps its own smaller settings).
PREVIEW_SIZE = 960
PREVIEW_FPS = 3
JPEG_QUALITY = 75
# An unanswered low-confidence move prompt re-fires (MoveDetector no longer advances its
# baseline at confirm time), so re-emission of the ambiguous_stone event is rate-limited.
IDLE_POLL_S = 0.25  # 没人要画面时多久看一次指令队列
AMBIG_REPROMPT_FRAMES = 40  # ~4s at ~10fps
# Per-frame latency trace: `touch` this file on the box to get one "vtrace" INFO line per processed frame
# (stage timings + what the frame decided), `rm` it to stop. Checked every frame, no restart needed.
TRACE_FLAG = "/tmp/katrain-vision-trace"
# Opt-in rolling 10-frame debug dump: `touch /tmp/katrain-vision-dump` (or set KATRAIN_VISION_DUMP=1)
# to capture the last 10 frames + metadata asynchronously to DUMP_DIR on anomaly/confirm events.
DUMP_FLAG = "/tmp/katrain-vision-dump"
DUMP_DIR = "/tmp/katrain-vision-dump-out"
DUMP_MAX_FRAMES = 10
DUMP_MAX_DIRS = 50
DUMP_QUEUE_MAXSIZE = 4


# Frames to skip after a lamp changes before measuring its glow: the LED board shows it asynchronously.
GLOW_SETTLE_FRAMES = 2

# Reference-frame check (2026-09-23). A cell whose ZNCC against the reference is at least this counts
# as structurally unchanged -- evidence, not proof, so every veto is bounded:
REFERENCE_ZNCC = 0.90
# ... a stone the game record knows but the detector now reads as EMPTY may be held through a long
# glare (far-side white stones were measured below the keep threshold for up to 45 s). If the hold is
# wrong (the player really took that stone off), the board surfaces it after this many frames plus
# Sync's own 7 s missing hold, so keep it well under a minute.
REFERENCE_HOLD_KEEP = 90  # frames, ~36 s at 2.3 fps
# Colour disagreements keep the short historical budget. Empty labels instead yield
# to repeated confidence-backed contradictions and one whole-board conflict witness.
REFERENCE_HOLD_SUPPRESS = 10  # frames, ~4 s at 2.3 fps -- colour disagreements only
# One qualified unaveraged refresh witness at most once per minute.
REFERENCE_ADVISORY_MEDIAN_DELTA = 5.0
REFERENCE_REFRESH_S = 60.0
REFERENCE_ANCHOR_ZNCC = 0.45
REFERENCE_MODES = ("off", "shadow", "on")

# 「不是落子」:用户在疑似落子弹窗上按下否认时,把**那一格当时的像素**存下来。
# 只要它还长成那样,这一格就不再被当成子 —— 判据跟参考帧同一个物理问题
# (「这还是用户看过的那张画面吗」),所以用同一个阈值。
#
# 释放条件是**像素变了**,不是帧数到期:用户真把子放上去时相关性当场掉下来,标签自动失效。
# 这一点很重要 —— 旧的「忽略」走 adopt='physical',把假阳性**收进基线**当成现实,
# 而且顺手销毁了参考帧(RESET_SYNC → _invalidate_reference),等于在最需要否决的时刻自废武功。
DENIAL_ZNCC = REFERENCE_ZNCC
LOCAL_BOOTSTRAP_SECONDS = 8.0
_STICKY_FAILURE_REASONS = frozenset({"board_lost", "degraded", "exposure", "camera_dropout"})


@dataclass(frozen=True)
class _ReferenceSource:
    # Only the last qualified unaveraged frame is selected, never re-read at adoption.
    bgr: np.ndarray
    gray: np.ndarray
    metadata: Any
    lighting: Any
    geometry: Any
    context: tuple


@dataclass
class _ReferenceAttempt:
    target: ReferenceTargetKey
    recovery_id: Any = None
    spent: int = 0
    not_before: float = 0.0
    failed_stream: int | None = None
    failed_seq: int = -1


@dataclass
class _ReferenceCandidate:
    token: tuple
    baseline: ReferenceTargetKey
    reference: ReferenceFrame
    metadata: Any
    lighting: Any
    geometry: Any
    created_at: float
    observations_left: int = 8


@dataclass
class _LocalWindow:
    token: str
    opened_monotonic: float
    deadline_monotonic: float
    expected_node_id: int | None
    expected_color: int
    geometry: Any
    last_camera_seq: int = 0
    last_camera_ts: float = 0.0
    light_reason: str | None = None
    light_bad_frames: int = 0
    light_first_camera_ts: float | None = None
    candidate: ConfirmedMove | None = None
    ambiguous_points: set[tuple[int, int]] = field(default_factory=set)
    raw_voted: np.ndarray | None = None
    raw_observed: np.ndarray | None = None
    gray: np.ndarray | None = None
    vetoing: bool = False
    lit: bool = False

    def reset_lighting(self) -> None:
        self.light_reason = None
        self.light_bad_frames = 0
        self.light_first_camera_ts = None

    def observe_lighting(self, reason, stats, camera_ts, controls_pending) -> dict:
        if reason is None or controls_pending or reason != self.light_reason:
            self.reset_lighting()
        if reason is not None and not controls_pending:
            self.light_reason = reason
            self.light_bad_frames += 1
            if self.light_first_camera_ts is None:
                self.light_first_camera_ts = camera_ts
        span_ms = 0.0 if self.light_first_camera_ts is None else (camera_ts - self.light_first_camera_ts) * 1000
        return {
            **stats,
            "reason": reason,
            "bad_frames": self.light_bad_frames,
            "span_ms": span_ms,
            "confirmed": self.light_bad_frames >= 3 and span_ms >= 1000,
        }


def _glow_roi(frame: np.ndarray, geometry, row: int, col: int):
    """The crop and ROI circle the lamp at (row, col) is looked for in.

    Split out so the glare probe below measures **exactly the pixels the lamp was looked for in** —
    a probe that picks its own window would answer a different question than the one that failed."""
    pts = np.asarray(geometry.points, dtype=float)
    sw, sh = getattr(geometry, "source_width", None), getattr(geometry, "source_height", None)
    sx = frame.shape[1] / sw if sw else 1.0
    sy = frame.shape[0] / sh if sh else 1.0
    here = pts[row][col]
    near = pts[row][col + 1] if col < pts.shape[1] - 1 else pts[row][col - 1]
    cx, cy = here[0] * sx, here[1] * sy
    cell = float(np.hypot((near[0] - here[0]) * sx, (near[1] - here[1]) * sy))
    radius = max(ROI_RADIUS_MIN_PX, ROI_CELLS * cell)
    x0, y0 = max(0, int(cx - radius) - 4), max(0, int(cy - radius) - 4)
    x1, y1 = min(frame.shape[1], int(cx + radius) + 5), min(frame.shape[0], int(cy + radius) + 5)
    return x0, y0, x1, y1, (cx - x0, cy - y0, radius)


def measure_led_glow(ref: np.ndarray, frame: np.ndarray, geometry, row: int, col: int):
    """Glow of the lamp at (row, col): the geometry calibrator's own lit-minus-dark blob measure
    (detect_led_centroid, same ROI rule), so `score` is in the units the calibration logs. Measured on the
    raw camera frame around the intersection (cropped, for speed); the strongest colour channel wins."""
    x0, y0, x1, y1, roi = _glow_roi(frame, geometry, row, col)
    results = [
        detect_led_centroid(ref[y0:y1, x0:x1], frame[y0:y1, x0:x1], channel=channel, roi=roi) for channel in range(3)
    ]
    # `ok` before `score`: `score` is only comparable between **successes**. `ambiguous_blobs` is the one
    # failure that carries a non-zero score (the losing blob's weight, not evidence that a lamp was found),
    # so ranking on score alone let a failed channel outrank a channel that had actually located the lamp.
    return max(results, key=lambda result: (result.ok, result.score))


CLIPPED_LEVEL = 250  # same "this pixel is blown out" level check_frame_exposure uses


def saturated_in_both_fraction(ref: np.ndarray, frame: np.ndarray, geometry, row: int, col: int) -> float:
    """Fraction of the lamp's own ROI that is pinned at the top of the range in **both** frames.

    This is the glare discriminator, and the conjunction is the whole point: specular reflection means
    those pixels are already at white before the lamp lights *and still at white after*, so lit-minus-dark
    is 0 and the lamp stays invisible however bright it gets. Either frame on its own is only a projection
    of that claim, and each projection lets a different impostor through:

    - **Reference alone** admits "there was a highlight here, and now something covers it". `low_signal`
      only says ``lit - ref < 15`` everywhere in the ROI, so ``ref=255, lit=0`` qualifies. On a lacquered
      board under a ceiling light the points that throw highlights are the same points stones land on —
      so a black stone placed on a highlight would read as glare and brighten, which is the positive
      feedback into the 09-24 freeze this discriminator exists to prevent.
    - **Lit frame alone** admits the camera's exposure drifting between the two frames. That window is
      narrow (lit saturated forces ``ref >= 240``, so only a <=15-grey drift stays on the `low_signal`
      path at all) but it is not empty, and brightening does not fix exposure drift either.

    What it separates, which `reason` cannot (every one of these reads back as `low_signal`, because the
    blue channel carries no lamp signal by construction): a hand over the lamp sits at mid-grey in both
    frames; a lamp that never lit leaves both at ambient; a stale geometry lock points this ROI at
    ordinary board. Only a real highlight is at white in both.
    """
    x0, y0, x1, y1, (rx, ry, radius) = _glow_roi(ref, geometry, row, col)
    # 每 4 个像素取一个 —— check_frame_exposure 判整帧过曝用的就是这个口径。判据问的是「有没有
    # 一片盖得住灯的高光」(阈值 2% 的 ROI,灯斑本身就有 450-2500px),降采样 16 倍仍然远大于 1 格,
    # 而全分辨率下这个探针比它旁边那个三通道测量还贵。
    step = 4
    dark_crop, lit_crop = ref[y0:y1:step, x0:x1:step], frame[y0:y1:step, x0:x1:step]
    if dark_crop.size == 0 or dark_crop.shape != lit_crop.shape:
        return 0.0
    keep = np.zeros(dark_crop.shape[:2], np.uint8)
    cv2.circle(keep, (int(round(rx / step)), int(round(ry / step))), max(1, int(round(radius / step))), 1, -1)
    inside = keep.astype(bool)
    if not inside.any():
        return 0.0
    # max across BGR, not grey: a highlight that has pinned any one channel already destroys the
    # lit-minus-dark signal on that channel, and the lamp only ever shows on one channel (green/red).
    both = (dark_crop.max(axis=2) >= CLIPPED_LEVEL) & (lit_crop.max(axis=2) >= CLIPPED_LEVEL)
    return float(both[inside].mean())


class _FrameTrace:
    """Stage timer for one loop iteration; only built while TRACE_FLAG exists."""

    def __init__(self, start: float):
        self.start = self.last = start
        self.parts: list[str] = []
        self.notes: list[str] = []

    def mark(self, stage: str) -> None:
        now = time.monotonic()
        self.parts.append(f"{stage}={(now - self.last) * 1000:.0f}")
        self.last = now

    def note(self, text: str) -> None:
        self.notes.append(text)

    def emit(self) -> None:
        total = (time.monotonic() - self.start) * 1000
        logger.info(
            "vtrace wall=%.3f total=%.0f %s | %s", time.time(), total, " ".join(self.parts), " ".join(self.notes)
        )


class InProcessAdapter:
    """Runs the vision pipeline in a background thread (dev mode).

    Mimics the VisionWorkerProcess API so VisionService can use either.
    """

    @property
    def supports_local_confirmation(self) -> bool:
        return self._ref_mode == "on" and callable(getattr(self._camera, "read_frame_identified", None))

    def __init__(self, config: dict[str, Any], camera=None, *, lighting_owner=None, lighting_disabled=False):
        self._config = config
        self._lighting_owner = lighting_owner
        self._lighting_disabled = lighting_disabled is True
        self._reference_target: ReferenceTargetKey | None = None
        self._reference_position: ReferenceTargetKey | None = None
        self._reference_origin = None
        self._reference_continuity_lost = False
        self._reference_source: _ReferenceSource | None = None
        self._reference_pair = []
        self._reference_candidate: _ReferenceCandidate | None = None
        self._reference_candidate_enabled = False
        self._candidate_attempted_token = None
        self._reference_attempt: _ReferenceAttempt | None = None
        self._reference_rebind_attempt = False
        self._reference_pending_at = time.monotonic()
        self._reference_reason = "owner evidence unavailable"
        self._reference_refresh_attempt_at = 0.0
        self._reference_conflict_attempted: set[tuple[int, int]] = set()
        self._reference_source_nonce = None
        self._reference_worker_generation = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._usb_requested = threading.Event()
        self._usb_ack = threading.Event()
        self._usb_lock = threading.Lock()
        self._usb_waiting_fresh = False
        self._usb_resumed_at = 0.0

        self._event_queue: queue.Queue = queue.Queue()
        self._on_event_notify: Callable[[], None] | None = None
        self._status: WorkerStatus = WorkerStatus()
        self._preview_jpeg: bytes | None = None
        self._preview_lock = threading.Lock()

        self._cmd_queue: queue.Queue = queue.Queue()

        # Components
        board_config = BoardConfig()
        self._owns_camera = camera is None
        self._require_geometry = camera is not None
        self._camera = camera or CameraManager(device_id=config.get("camera_device", 0))
        self._motion_filter = MotionFilter(pixel_diff_threshold=13, illumination_invariant=True)
        self._motion_mask_cache = MotionRoiMaskCache()
        self._last_motion_log: float | None = None
        self._last_motion_at: float | None = None
        self._last_motion_roi_ratio: float | None = None
        self._last_motion_full_ratio: float | None = None
        self._board_finder = BoardFinder(camera_config=CameraConfig())
        # Hysteresis (weak-light flicker fix): the detector runs at the lower "keep"
        # threshold; board assignment requires the full "add" threshold for cells that
        # were empty in the last stable board (see BoardStateExtractor._passes_hysteresis).
        self._add_threshold = config.get("confidence_threshold", 0.5)
        self._keep_threshold = config.get("confidence_keep") or max(0.25, self._add_threshold - 0.15)
        # Sustain tier (VisionServiceConfig.confidence_sustain): the detector runs at this lower
        # threshold, but sub-keep detections only ever reach board assignment, where they can keep
        # an existing stone alive and never add one. Absent -> keep (the pre-2026-09-22 behaviour).
        self._sustain_threshold = min(config.get("confidence_sustain") or self._keep_threshold, self._keep_threshold)
        self._enhance_mode = config.get("enhance", "clahe")
        # Static-scene rolling average (weak-light noise ~4.7x down at n=8); reset on
        # motion / geometry change / session reset so scene changes never ghost.
        self._averager = FrameAverager(config.get("frame_average", 8))
        self._last_bstats = None  # latest BrightnessStats (for the periodic log line)
        self._runtime_exposure: RuntimeExposureSuppressor | None = (
            RuntimeExposureSuppressor() if config.get("auto_exposure", "hardware") != "off" else None
        )
        self._exposure_pending_gen: int | None = None
        self._exposure_settle_frames: int = 0
        self._pending_ambient_emit: bool = False
        self._last_exposure_stream_gen: int | None = None
        self._local_exposure_rebootstrap: bool = False
        self._detector = StoneDetector(
            config.get("model_path", ""),
            backend=config.get("backend", "ultralytics"),
            confidence_threshold=self._sustain_threshold,
            imgsz=int(config.get("imgsz", 960)),
        )
        self._state_extractor = BoardStateExtractor(board_config)
        # Geometry-lock warps add a 1-cell margin (matching baipu_autolabel training images), so the
        # mapping for that path needs the matching border. BoardFinder fallback keeps border 0.
        # Stone parallax is calibrated in THIS warp's grid, so only this extractor may receive it.
        parallax_cfg = config.get("parallax")
        self._state_extractor_locked = BoardStateExtractor(
            BoardConfig(
                grid_size=board_config.grid_size,
                board_width_mm=board_config.board_width_mm,
                board_length_mm=board_config.board_length_mm,
                margin_cells=DEFAULT_MARGIN_CELLS,
            ),
            parallax=ParallaxParams(**parallax_cfg) if parallax_cfg else None,
        )
        # No calibration file: set_geometry derives the mount's parallax from each lock it receives.
        self._parallax_auto = bool(config.get("parallax_auto")) and not parallax_cfg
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
        self._hint_dark_frame = None
        self._hint_glow_shown_at = None
        self._ordinary_lighting: tuple[set[tuple[int, int]], set[tuple[int, int]]] = (set(), set())
        self._lit_points: set[tuple[int, int]] = set()
        self._masked_lit_points: set[tuple[int, int]] = set()
        # Guidance-lamp glow (ambient LED brightness loop, 2026-09-22): the raw frame from just before a lamp
        # came on is the dark reference; newly lit cells are measured once the lamp shows (led_glow event).
        self._last_raw: np.ndarray | None = None
        self._glow_ref: np.ndarray | None = None
        # Reference-frame check: the last frame whose *raw* board matched the authoritative target, kept as
        # normalised per-cell patches in memory only -- never a file, one reference at a time.
        self._ref_mode = str(config.get("reference_check", "shadow"))
        if self._ref_mode not in REFERENCE_MODES:
            # Only argparse validates the CLI; a config dict could say "On" or "true" and silently get
            # shadow. Say so, and fall back to the mode that changes nothing.
            logger.warning("reference_check=%r is not one of %s; using 'shadow'", self._ref_mode, REFERENCE_MODES)
            self._ref_mode = "shadow"
        self._ref_sampler: CellSampler | None = None
        self._reference: ReferenceFrame | None = None
        self._ref_compare_failed = False  # 只吼一次的闩
        self._ref_disagree = None  # 上一帧被参考帧否决的格子(逐格掩码)
        self._ref_stale = False  # older target; only authority-agreeing cells can compare
        grid = (board_config.grid_size, board_config.grid_size)
        self._ref_hold = np.zeros(grid, dtype=int)  # veto frames spent per cell, over this reference's life
        self._ref_disputed = np.zeros(grid, dtype=bool)
        self._ref_evidence = np.zeros(grid, dtype=int)
        self._ref_released = np.zeros(grid, dtype=bool)  # cells whose budget ran out: no longer vetoed
        self._ref_vetoing = False  # the last check disagreed somewhere (applied in "on", logged in shadow)
        self._ref_log_frame = -1
        self._ref_taken_at = 0.0  # monotonic time of the last capture or refresh
        # 「不是落子」的用户标签:{(row, col): 归一化后的那一格样本}。与参考帧同一个采样器,
        # 换了单应/换了帧尺寸就一起作废(样本对不上新的像素块)。
        self._denied: dict[tuple[int, int], np.ndarray] = {}
        self._pending_denials: set[tuple[int, int]] = set()
        self._denial_unlit_wait: dict[tuple[int, int], int] = {}
        self._denial_sampler: CellSampler | None = None
        self._last_ref_gray: np.ndarray | None = None
        self._last_ref_sim: np.ndarray | None = None
        self._glow_pending: set[tuple[int, int]] = set()
        self._glow_lit_at = 0.0
        self._glow_wait = 0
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
        self._last_published_board: np.ndarray | None = None
        self._consecutive_none_frames: int = 0
        self._diag_ring: deque = deque(maxlen=10)
        self._dump_ring: deque = deque(maxlen=DUMP_MAX_FRAMES)
        self._dump_queue: queue.Queue = queue.Queue(maxsize=DUMP_QUEUE_MAXSIZE)
        self._dump_thread: threading.Thread | None = None
        self._dump_lock = threading.Lock()
        self._dump_cv = threading.Condition()
        self._dump_pending = 0

        # Diagnostics observer (admin vision lab): None in production. When set it only receives copies of
        # what one processing batch already computed; it never re-runs inference or stateful logic.
        self._observer = None
        self._observer_interval = 0.5
        self._observer_last = 0.0
        self._viewer_active = False
        self._game_over = False
        self._bound = False
        self._monitor = False
        self._paused = False
        self._move_armed = False
        self._last_preview_time = 0.0
        self._geometry = None
        self._frame_count = 0
        self._shadow_dropped_since_log = 0
        # 2-frame per-cell voting (ported from worker.py): a cell only updates when two
        # consecutive frames agree; otherwise it holds the last stable value.
        self._prev_observed_board: np.ndarray | None = None
        self._last_stable_board: np.ndarray | None = None
        # Counts board OBSERVATIONS (a frame that produced a stable board), not camera
        # reads or loop iterations. Stamped onto both the published status and every
        # ConfirmedMove so a consumer can tell whether a board reading is newer than the
        # confirmation it is being used to judge.
        self._observation_seq = 0
        self._binding_epoch = 0
        self._expected_revision = 0
        self._authority_versioned = True
        # Local play keeps the camera/exposure ready, but only these bounded activities
        # are allowed through the inference gate. `_paused` remains the free-play gate.
        self._local_confirmation_mode = False
        self._local_confirmation_session_id: str | None = None
        self._local_confirmation_game_id: str | None = None
        self._local_mode_generation = 0
        self._local_bootstrap_state = "idle"
        self._local_bootstrap_deadline = 0.0
        self._local_last_camera_seq = 0
        self._local_window: _LocalWindow | None = None

    def set_geometry(self, geometry) -> None:
        if self._local_confirmation_mode:
            self._local_window = None
            self._local_bootstrap_state = "unavailable"
        self._local_exposure_rebootstrap = False
        self._sync.invalidate_confirmed_move()
        self._geometry = geometry
        self._motion_mask_cache.invalidate()
        self._motion_filter.reset()
        self._ref_sampler = None
        self._invalidate_reference("geometry")  # patches are tied to this warp
        self._drop_denials("geometry")  # 否认样本也是按这个 warp 采的
        if self._parallax_auto:
            params = None
            if geometry is not None:
                try:
                    params = mount_parallax_for_lock(geometry)
                except Exception:  # a lock it cannot read turns the correction off, never recognition
                    logger.warning("vision parallax off: cannot derive it from this geometry lock", exc_info=True)
            self._state_extractor_locked.parallax = params
            if params is not None:
                logger.info(
                    "vision parallax auto: nadir=(%.3f,%.3f) k=%.6f from the geometry lock",
                    params.nadir_fx,
                    params.nadir_fy,
                    params.k,
                )

    def _motion_mask(self, frame: np.ndarray) -> np.ndarray | None:
        """Return the cached board-region mask for the active geometry lock."""
        if self._geometry is None:
            return None
        return self._motion_mask_cache.get(
            frame.shape,
            getattr(self._geometry, "corners", None),
            (getattr(self._geometry, "source_width", None), getattr(self._geometry, "source_height", None)),
        )

    def _motion_diagnostic(self) -> str:
        """Format the latest region and full-frame motion ratios for periodic logs."""
        full = "N/A" if self._last_motion_full_ratio is None else f"{self._last_motion_full_ratio:.3f}"
        if self._last_motion_roi_ratio is None:
            return f"full:N/A/full:{full}"
        return f"roi:{self._last_motion_roi_ratio:.3f}/full:{full}"

    def _motion_is_stable(self, frame: np.ndarray) -> bool:
        """Apply board-region motion gating and reset the average when the scene moves."""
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

    def _warp_frame(self, frame):
        if self._geometry is not None:
            # Reconcile the live frame to the resolution M was calibrated at (no-op when they match
            # or the lock predates source_width/height), then add the same 1-cell margin the training
            # labeler uses, so serve geometry == train.
            M = adjust_M_for_resolution(
                self._geometry.M,
                (getattr(self._geometry, "source_width", None), getattr(self._geometry, "source_height", None)),
                (frame.shape[1], frame.shape[0]),
            )
            warped = warp_with_margin(frame, M, int(self._geometry.out_size), margin_cells=DEFAULT_MARGIN_CELLS)
            return warped, True
        if self._require_geometry:
            return None, False
        return self._board_finder.find_focus(frame, min_threshold=20, use_clahe=self._config.get("use_clahe", False))

    def _game_stone_sustain(self, weak: list, w: int, h: int) -> list:
        """The sustain-tier (below keep) detections allowed into board assignment: only those sitting within
        SUSTAIN_RADIUS of a stone the game or setup target already contains. Owner rule 2026-09-22:
        the 0.20 tier exists so a placed stone never reads as empty or as the other colour. The camera's
        own last stable board is not "played": a shadow read as a stone once (E1 on the RK3562) must not
        get the tier."""
        exp = self._expected_np
        if not weak or exp is None or not (self._bound or self._monitor):
            return []
        gs = exp.shape[0]
        points = self._active_extractor().detection_points(weak, img_w=w, img_h=h)
        kept = []
        for det, (fy, fx, _cls, _conf) in zip(weak, points):
            r, c = int(round(fy)), int(round(fx))
            if 0 <= r < gs and 0 <= c < gs and int(exp[r][c]) != EMPTY and math.hypot(fy - r, fx - c) <= SUSTAIN_RADIUS:
                kept.append(det)
        return kept

    def _invalidate_reference(self, reason: str) -> None:
        """Retire unusable evidence without refilling the ordinary target budget."""
        self._reference_reason = reason
        if self._reference is not None:
            logger.info("refcheck reference dropped: %s", reason)
        self._reference = None
        self._reference_position = None
        self._reference_origin = None
        self._reference_candidate = None
        self._clear_reference_source()
        self._ref_stale = False
        self._last_ref_sim = None
        self._reset_reference_budget()

    def _reset_reference_budget(self) -> None:
        self._ref_hold[:] = 0
        self._ref_released[:] = False
        self._ref_vetoing = False

    def _sampler_for(self, gray: np.ndarray) -> CellSampler:
        """The cell sampler for this frame size, built once per (geometry lock, frame size)."""
        h, w = gray.shape[:2]
        if self._ref_sampler is None or (self._ref_sampler.img_w, self._ref_sampler.img_h) != (w, h):
            extractor = self._active_extractor()
            self._ref_sampler = build_sampler(w, h, extractor.config, extractor.parallax)
        return self._ref_sampler

    def _drop_denials(self, reason: str) -> None:
        if self._denied:
            logger.info("not-a-stone: dropping %d label(s) (%s)", len(self._denied), reason)
        self._denied.clear()
        self._pending_denials.clear()
        self._denial_unlit_wait.clear()
        self._denial_sampler = None

    def _deny_stone(self, row: int, col: int) -> None:
        """用户按了「不是落子」:采样未被 LED 照亮的画面。

        存不下就直接说(这一格现在没法比对 —— 过曝、死黑或者压根没有结构),不要假装记住了:
        「记住了但永远比不上」和「没记住」在用户那里看起来一样,而前者会让我们以为这条需求生效了。
        """
        cell = (row, col)
        if cell in self._lit_points or cell in self._denial_unlit_wait or self._last_ref_gray is None:
            # The last gray frame may contain lamp glare (or no frame exists yet).
            # Keep the user's feedback until a fresh, settled dark frame arrives.
            self._pending_denials.add(cell)
            return
        self._store_denial(row, col, self._last_ref_gray)

    def _store_denial(self, row: int, col: int, gray: np.ndarray) -> bool:
        sampler = self._sampler_for(gray)
        if self._denial_sampler is not sampler:
            self._denied.clear()  # patches from another warp/frame-size are not comparable
            self._denial_sampler = sampler
        patch = sample_cell(sampler, gray, row, col)
        if patch is None:
            logger.warning(
                "not-a-stone (%d,%d): this cell cannot be compared right now (flat/blown/crushed) — "
                "the label was NOT stored",
                row,
                col,
            )
            return False
        self._denied[(row, col)] = patch
        logger.info("not-a-stone (%d,%d) stored; %d cell(s) now denied", row, col, len(self._denied))
        return True

    def _consume_pending_denials(self, gray: np.ndarray) -> None:
        # SET_LIT_POINTS([]) can precede the serial board actually going dark.
        # Count only new warped frames, using the same settle budget as LED glow.
        for cell in list(self._denial_unlit_wait):
            if cell in self._lit_points:
                continue
            remaining = self._denial_unlit_wait[cell] - 1
            if remaining:
                self._denial_unlit_wait[cell] = remaining
            else:
                del self._denial_unlit_wait[cell]
        for row, col in list(self._pending_denials):
            cell = (row, col)
            if cell in self._lit_points or cell in self._denial_unlit_wait:
                continue
            if self._store_denial(row, col, gray):
                self._pending_denials.discard(cell)

    def _live_denials(self, gray: np.ndarray | None) -> list[tuple[int, int]]:
        """本帧仍然站得住的否认标签,顺手丢掉已经失效的。**每帧只调一次**(要采样)。

        标签在**像素变了**的那一刻失效 —— 用户真把子放到那一格上时相关性当场掉下来。
        这比任何帧数上限都准:它问的正是用户当初在看的那个问题。
        """
        if not self._denied:
            return []
        sampler = self._denial_sampler
        if gray is None or sampler is None or gray.shape[:2] != (sampler.img_h, sampler.img_w):
            return list(self._denied)  # 这一帧没法比 —— 不比就不算证伪,标签继续有效
        live = []
        for cell in list(self._denied):
            now = sample_cell(sampler, gray, cell[0], cell[1])
            if now is not None and cell_zncc(self._denied[cell], now) < DENIAL_ZNCC:
                del self._denied[cell]
                logger.info("not-a-stone (%d,%d) released: the pixels changed", cell[0], cell[1])
            else:
                live.append(cell)
        return live

    def _mask_denied(self, board: np.ndarray, cells: list[tuple[int, int]]) -> np.ndarray:
        """把 `cells` 里还占着子的格子打成 EMPTY,返回副本(没有要改的就返回原对象)。

        **不写回 `_last_stable_board`**:那是识别自己的历史,把结论灌回去会让它通过自己
        污染的状态自我印证 —— 同 `_reference_check` 那条边界。
        """
        hits = [(r, c) for r, c in cells if board[r][c] != EMPTY]
        if not hits:
            return board
        effective = board.copy()
        for row, col in hits:
            effective[row][col] = EMPTY
        logger.info("not-a-stone suppresses %s", ", ".join(f"({r},{c})" for r, c in hits))
        return effective

    def _reference_check(self, board, gray, *, raw_observed=None, confidences=None, raw_detections: list | None = None):
        """Historical evidence only applies where its label still matches authority.

        Repeated confidence-backed contradictions withdraw empty-label permission. An
        unresolved whole-board witness uses the existing ambiguous confirmation flow.
        """
        reference = self._reference
        self._ref_vetoing = False
        self._ref_disagree = None
        self._last_ref_sim = None
        if reference is None or gray is None or self._expected_np is None or not self._reference_live():
            return board
        sampler = reference.sampler
        if gray.shape[:2] != (sampler.img_h, sampler.img_w):
            self._reference_candidate = None
            self._clear_reference_source()
            return board
        try:
            unchanged, sim = reference.unchanged(gray, REFERENCE_ZNCC)
        except Exception:
            if not self._ref_compare_failed:
                self._ref_compare_failed = True
                logger.warning("refcheck comparison failed; skipping this frame, keeping the reference", exc_info=True)
            return board
        if not self._reference_live():
            return board
        self._last_ref_sim = sim
        valid = reference.board == self._expected_np
        for row, col in self._lit_points:
            valid[row, col] = False
        if (
            raw_observed is not None
            and confidences is not None
            and self._reference_source is not None
            and not self._lit_points
        ):
            evidence = unchanged & valid & (reference.board == EMPTY) & (raw_observed != EMPTY) & ~self._ref_released
            confidence_backed = np.zeros_like(evidence)
            for (row, col), confidence in confidences.items():
                confidence_backed[row, col] = confidence >= self._add_threshold
            evidence &= confidence_backed
            next_evidence = np.zeros_like(self._ref_evidence)
            next_evidence[evidence] = self._ref_evidence[evidence] + 1
            conflict = evidence & (next_evidence >= self._move_detector.consistency_frames)
            if conflict.any():
                conflict_cells = {(int(r), int(c)) for r, c in zip(*np.where(conflict))}
                witnessed = None
                if conflict_cells - self._reference_conflict_attempted:
                    self._reference_conflict_attempted.update(conflict_cells)
                    source = self._reference_source
                    with self._time_reference_witness("conflict"):
                        result = self._call_witness_reference(
                            source, self._reference_target, raw_detections=raw_detections
                        )
                        if result is not None:
                            accepted = [False]
                            if self._commit_reference(source, lambda: accepted.__setitem__(0, True)) and accepted[0]:
                                witnessed = result
                if not self._reference_live():
                    self._last_ref_sim = None
                    return board
                resolved = conflict & (witnessed == raw_observed) if witnessed is not None else np.zeros_like(conflict)
                unresolved = conflict & ~resolved
                self._ref_released |= conflict
                self._ref_disputed |= unresolved
                if unresolved.any():
                    self._reference_reason = "reference empty label disputed"
            self._ref_evidence[:] = next_evidence
        disagree = unchanged & valid & (board != reference.board) & ~self._ref_released
        self._ref_hold[disagree] += 1
        missing = (reference.board != EMPTY) & (board == EMPTY)
        invented = (reference.board == EMPTY) & (board != EMPTY)
        limit = np.where(missing, REFERENCE_HOLD_KEEP, REFERENCE_HOLD_SUPPRESS)
        exhausted = disagree & ~invented & (self._ref_hold > limit)
        self._ref_released |= exhausted
        disagree &= ~exhausted
        self._ref_disagree = disagree
        self._ref_vetoing = bool(disagree.any())
        if self._ref_vetoing and self._frame_count != self._ref_log_frame:
            self._ref_log_frame = self._frame_count
            rows, cols = np.nonzero(disagree)
            logger.info(
                "refcheck %s %d cell(s): %s",
                "keeps" if self._ref_mode == "on" else "would keep",
                len(rows),
                ", ".join(f"({r},{c}) zncc={sim[r,c]:.2f}" for r, c in zip(rows[:4], cols[:4])),
            )
        if not self._reference_live():
            self._ref_vetoing = False
            self._ref_disagree = None
            return board
        if self._ref_mode != "on" and not (self._monitor and self._ref_mode == "shadow"):
            return board
        effective = board.copy()
        effective[disagree] = reference.board[disagree]
        return effective

    def _lighting_snapshot(self):
        if self._lighting_disabled:
            return None
        owner = self._lighting_owner
        if owner is None:
            return None
        try:
            token = owner.reference_lighting_snapshot()
            if (
                token.available
                and token.all_dark
                and token.request_revision == token.shown_revision
                and token.shown_at is not None
            ):
                return token
        except Exception:
            logger.warning("reference lighting snapshot unavailable", exc_info=True)
        return None

    def _camera_current(self, metadata) -> bool:
        check = getattr(self._camera, "is_frame_metadata_current", None)
        try:
            return metadata is not None and callable(check) and check(metadata) is True
        except Exception:
            return False

    def _origin_current(self, metadata, lighting, geometry) -> bool:
        return (
            geometry is self._geometry
            and self._camera_current(metadata)
            and (self._lighting_disabled or (lighting is not None and lighting == self._lighting_snapshot()))
        )

    def _reference_live(self):
        # A later lamp request retires acquisition/retention permission, not the
        # correctly captured historical pixels. Lit cells are excluded separately.
        if self._reference_origin is None:
            return False
        metadata, _, geometry = self._reference_origin
        if self._reference_continuity_lost or geometry is not self._geometry or not self._camera_current(metadata):
            self._reference_continuity_lost = True
            return False
        return True

    def _commit_reference_origin(self, origin, commit) -> bool:
        metadata, lighting, geometry = origin
        # Owner checks, image construction and model work MUST stay outside the LED lock.
        if not self._origin_current(metadata, lighting, geometry):
            self._reference_reason = "owner continuity changed"
            return False
        if self._lighting_disabled:
            commit()
            return True
        try:
            return bool(self._lighting_owner.try_commit_reference_lighting(lighting, commit))
        except Exception:
            logger.warning("reference lighting commit rejected", exc_info=True)
            return False

    def _commit_reference(self, source, commit, *, target=None) -> bool:
        if target is not None and target != self._reference_target:
            return False
        return self._commit_reference_origin((source.metadata, source.lighting, source.geometry), commit)

    def _clear_reference_source(self):
        self._reference_source = None
        self._reference_pair.clear()

    def _observe_reference_source(self, bgr, metadata):
        """Qualify two distinct owner frames; freeze ONLY the last frame's raw pixels."""
        self._reference_source = None
        if self._ref_mode == "off":
            self._reference_pair.clear()
            return
        if self._reference_origin is not None:
            self._reference_live()
        token = self._lighting_snapshot()
        if (
            self._geometry is None
            or metadata is None
            or not self._camera_current(metadata)
            or (not self._lighting_disabled and token is None)
            or self._usb_requested.is_set()
            or self._usb_waiting_fresh
            or not metadata.ownership_known
            or metadata.controls_requested_generation != metadata.controls_applied_generation
            or metadata.controls_completed_at is None
            or metadata.camera_read_monotonic <= metadata.controls_completed_at
            or not (metadata.controls_effective is True or (metadata.controls_effective is False and metadata.advisory))
            or (token is not None and metadata.camera_read_monotonic <= token.shown_at + 0.2)
        ):
            self._reference_pair.clear()
            self._reference_candidate = None
            self._reference_reason = "camera or lighting qualification pending"
            return
        ok, reason, stats = check_frame_exposure(bgr)
        if not ok:
            self._reference_pair.clear()
            self._reference_candidate = None
            self._reference_reason = reason
            return
        context = (
            id(self._geometry),
            bgr.shape,
            metadata.stream_generation,
            metadata.controls_requested_generation,
            metadata.controls_applied_generation,
            metadata.controls_effective,
            metadata.advisory,
            token,
        )
        if self._reference_pair and self._reference_pair[-1][0] != context:
            self._reference_pair.clear()
            self._reference_candidate = None
        if self._reference_pair and metadata.frame_seq <= self._reference_pair[-1][1]:
            return
        self._reference_pair.append((context, metadata.frame_seq, stats["median"], metadata))
        self._reference_pair = self._reference_pair[-2:]
        if len(self._reference_pair) < 2:
            return
        if metadata.advisory and abs(self._reference_pair[0][2] - stats["median"]) > REFERENCE_ADVISORY_MEDIAN_DELTA:
            self._reference_reason = "advisory exposure unstable"
            return
        raw = bgr.copy()
        raw.flags.writeable = False
        gray = to_gray(raw)
        gray.flags.writeable = False
        self._reference_source = _ReferenceSource(raw, gray, metadata, token, self._geometry, context)
        candidate = self._reference_candidate
        if candidate is not None:
            candidate.observations_left -= 1
            if (
                time.monotonic() - candidate.created_at >= 5
                or candidate.observations_left <= 0
                or not self._origin_current(candidate.metadata, candidate.lighting, candidate.geometry)
            ):
                self._reference_candidate = None

    @contextmanager
    def _time_reference_witness(self, kind):
        self._reference_witness_started_at = None
        try:
            yield
        finally:
            started = self._reference_witness_started_at
            self._reference_witness_started_at = None
            if started is not None:
                # Includes preprocessing, inference, stateless assignment, feature preparation
                # and final owner gate. Always outside the LED lock; cooldown has no sleep.
                logger.info("reference witness %s elapsed_ms=%.1f", kind, (time.perf_counter() - started) * 1000)

    def _call_witness_reference(self, source, target, on_start=None, *, raw_detections: list | None = None):
        """Invoke `_witness_reference` with cached unaveraged detections only if unpatched."""
        if (
            raw_detections is not None
            and getattr(self._witness_reference, "__func__", None) is InProcessAdapter._witness_reference
        ):
            if on_start is None:
                return self._witness_reference(source, target, detections=raw_detections)
            return self._witness_reference(source, target, on_start, detections=raw_detections)
        if on_start is None:
            return self._witness_reference(source, target)
        return self._witness_reference(source, target, on_start)

    def _witness_reference(self, source, target, on_start=None, *, detections: list | None = None):
        if source is None or not self._origin_current(source.metadata, source.lighting, source.geometry):
            return None
        if target != self._reference_target:
            return None
        try:
            self._reference_witness_started_at = time.perf_counter()
            if on_start is not None:
                on_start()
            if detections is None:
                image = enhance_for_inference(source.bgr.copy(), self._enhance_mode)
                detections = self._detector.detect(image)
            else:
                image = source.bgr
            if any(d.class_id not in (0, 1) for d in detections):
                return None
            active = self._active_extractor()
            # A separate stateless extractor is cheap; the detector instance is shared.
            extractor = BoardStateExtractor(active.config, parallax=active.parallax)
            board = extractor.detections_to_board(
                [d for d in detections if d.confidence >= self._add_threshold],
                img_w=image.shape[1],
                img_h=image.shape[0],
            )
            if target != self._reference_target or not self._origin_current(
                source.metadata, source.lighting, source.geometry
            ):
                return None
            return board
        except Exception:
            logger.warning("unaveraged reference witness failed", exc_info=True)
            return None

    def _install_reference(self, reference, source, target, now, *, reset_permissions=True):
        # Only worker-local assignments: safe to run under the LED owner's existing lock.
        self._reference = reference
        self._reference_position = target
        self._reference_origin = (source.metadata, source.lighting, source.geometry)
        self._reference_continuity_lost = False
        self._ref_stale = False
        self._ref_compare_failed = False
        self._ref_taken_at = now
        self._reference_reason = None
        if reset_permissions:
            self._reset_reference_budget()
            self._ref_disputed[:] = False
            self._ref_evidence[:] = 0
            self._reference_conflict_attempted.clear()

    def _witness_cell_unaveraged_detections(
        self, raw_warped: np.ndarray, row: int, col: int, color: int, *, min_conf: float
    ) -> tuple[bool, float, list | None]:
        """Verify on a single unaveraged frame that `(row, col)` holds `color`, returning detections too."""
        try:
            h, w = raw_warped.shape[:2]
            image = enhance_for_inference(raw_warped.copy(), self._enhance_mode)
            detections = self._detector.detect(image)
            active = self._active_extractor()
            extractor = BoardStateExtractor(active.config, parallax=active.parallax)
            filtered = [d for d in detections if d.confidence >= min_conf]
            color_confs = extractor.cell_color_confidences(filtered, img_w=w, img_h=h)
            conf = float(color_confs.get((row, col, color), 0.0))
            return conf >= min_conf, conf, detections
        except Exception:
            logger.warning("unaveraged cell witness failed", exc_info=True)
            return False, 0.0, None

    def _witness_cell_unaveraged(
        self, raw_warped: np.ndarray, row: int, col: int, color: int, *, min_conf: float
    ) -> tuple[bool, float]:
        """Verify on a single unaveraged frame that `(row, col)` holds a stone of `color`."""
        ok, conf, _ = self._witness_cell_unaveraged_detections(raw_warped, row, col, color, min_conf=min_conf)
        return ok, conf

    def _maybe_capture_reference(self, board, observed, gray, *, raw_detections: list | None = None):
        expected, target, source = self._expected_np, self._reference_target, self._reference_source
        if (
            self._ref_mode == "off"
            or gray is None
            or source is None
            or target is None
            or not self._game_active
            or self._monitor
            or (self._paused and not self._local_confirmation_mode)
            or self._lit_points
            or expected is None
            or hashlib.sha256(np.asarray(expected, dtype=np.int8, order="C").tobytes()).hexdigest()
            != target.board_digest
            or self._move_detector.pending_move is not None
            or self._ref_vetoing
            or not np.array_equal(board, expected)
            or not np.array_equal(observed, expected)
            or not np.array_equal(gray, source.gray)
        ):
            return
        now = time.monotonic()
        if self._reference is not None and self._reference_position == target and self._reference_live():
            if now - max(self._ref_taken_at, self._reference_refresh_attempt_at) >= REFERENCE_REFRESH_S:
                self._refresh_reference(gray, now, raw_detections=raw_detections)
            return
        attempt = self._reference_attempt
        if attempt is None or attempt.target != target or attempt.spent >= 2 or now < attempt.not_before:
            return
        if attempt.spent and attempt.failed_stream == source.metadata.stream_generation:
            if any(entry[1] <= attempt.failed_seq for entry in self._reference_pair):
                return

        def started():
            attempt.spent += 1
            attempt.not_before = now + 1.0
            attempt.failed_stream = source.metadata.stream_generation
            attempt.failed_seq = source.metadata.frame_seq

        spent_before = attempt.spent
        adopted = False
        try:
            with self._time_reference_witness("ordinary"):
                witnessed = self._call_witness_reference(source, target, started, raw_detections=raw_detections)
                if witnessed is None or not np.array_equal(witnessed, expected):
                    self._reference_reason = "unaveraged witness mismatch"
                    return
                reference = ReferenceFrame(self._sampler_for(source.gray), source.gray, expected)
                adopted = self._commit_reference(
                    source, lambda: self._install_reference(reference, source, target, now), target=target
                )
                if not adopted:
                    self._reference_reason = "owner changed before adoption"
        except Exception:
            self._reference_reason = "reference preparation failed"
            logger.warning("optional reference preparation failed", exc_info=True)
        finally:
            if not adopted and attempt.spent > spent_before:
                attempt.not_before = max(attempt.not_before, time.monotonic() + 1.0)

    def _refresh_reference(self, gray, now, *, raw_detections: list | None = None):
        source, target = self._reference_source, self._reference_target
        if (
            source is None
            or target != self._reference_position
            or self._reference is None
            or not np.array_equal(gray, source.gray)
            or now - self._reference_refresh_attempt_at < REFERENCE_REFRESH_S
        ):
            return

        def started():
            self._reference_refresh_attempt_at = now

        try:
            with self._time_reference_witness("refresh"):
                witnessed = self._call_witness_reference(source, target, started, raw_detections=raw_detections)
                if witnessed is None or not np.array_equal(witnessed, self._reference.board):
                    self._reference_reason = "refresh witness mismatch"
                    return
                reference = ReferenceFrame(self._reference.sampler, source.gray, witnessed)
                # Refresh never resurrects disputed/released authority on the same map.
                if self._commit_reference(
                    source,
                    lambda: self._install_reference(reference, source, target, now, reset_permissions=False),
                    target=target,
                ):
                    logger.info("refcheck refreshed: qualified unaveraged witness")
                else:
                    self._reference_reason = "refresh owner gate rejected"
        except Exception:
            self._reference_reason = "refresh preparation failed"
            logger.warning("optional reference refresh preparation failed", exc_info=True)

    def _stage_reference_candidate(self, move, board, observed, gray, *, raw_detections: list | None = None):
        target, source = self._reference_target, self._reference_source
        if (
            target is None
            or source is None
            or (not self._reference_candidate_enabled and self._local_window is None)
            or self._monitor
            or not self._game_active
            or self._lit_points
            or self._reference_candidate is not None
            or self._candidate_attempted_token == move.token
            or move.token[:2] != (target.binding_epoch, target.expected_revision)
            or not np.array_equal(board, observed)
            or not np.array_equal(gray, source.gray)
        ):
            return

        def started():
            self._candidate_attempted_token = move.token

        try:
            with self._time_reference_witness("candidate"):
                witnessed = self._call_witness_reference(source, target, started, raw_detections=raw_detections)
                if witnessed is None or not np.array_equal(witnessed, board):
                    return
                reference = ReferenceFrame(self._sampler_for(source.gray), source.gray, board)
                candidate = _ReferenceCandidate(
                    move.token, target, reference, source.metadata, source.lighting, source.geometry, time.monotonic()
                )
                if not self._commit_reference(
                    source, lambda: setattr(self, "_reference_candidate", candidate), target=target
                ):
                    self._reference_candidate = None
        except Exception:
            self._reference_candidate = None
            logger.warning("optional reference candidate preparation failed", exc_info=True)

    def _observe_candidate_board(self, board, observed):
        candidate, source = self._reference_candidate, self._reference_source
        if (
            candidate is not None
            and source is not None
            and source.metadata.stream_generation == candidate.metadata.stream_generation
            and source.metadata.frame_seq > candidate.metadata.frame_seq
            and (
                not np.array_equal(board, candidate.reference.board)
                or not np.array_equal(observed, candidate.reference.board)
            )
        ):
            self._reference_candidate = None

    def _accept_reference_candidate(self, data):
        target = data.get("accepted_target")
        # A late receipt must not touch the reference, budgets, or permissions.
        if target is None or target != self._reference_target:
            return
        candidate = self._reference_candidate
        if (
            candidate is None
            or candidate.token != tuple(data.get("move_token", ()))
            or candidate.baseline != data.get("baseline_target")
            or candidate.baseline.expected_node_id != data.get("accepted_parent_node_id")
            or candidate.baseline.source_nonce != target.source_nonce
            or candidate.baseline.worker_generation != target.worker_generation
            or candidate.baseline.binding_epoch != target.binding_epoch
            or time.monotonic() - candidate.created_at >= 5
            or candidate.observations_left <= 0
            or not np.array_equal(candidate.reference.board, data.get("accepted_board"))
            or hashlib.sha256(np.asarray(candidate.reference.board, dtype=np.int8, order="C").tobytes()).hexdigest()
            != target.board_digest
            or not self._origin_current(candidate.metadata, candidate.lighting, candidate.geometry)
        ):
            return
        if self._reference_position == target and self._reference_origin is not None:
            old_metadata = self._reference_origin[0]
            if (
                old_metadata.stream_generation != candidate.metadata.stream_generation
                or old_metadata.frame_seq >= candidate.metadata.frame_seq
            ):
                return
        now = time.monotonic()

        def commit():
            self._install_reference(candidate.reference, candidate, target, now)
            self._reference_candidate = None

        self._commit_reference(candidate, commit, target=target)

    @staticmethod
    def _metadata_controls_confirmed(metadata) -> bool:
        if metadata is None:
            return False
        if not getattr(metadata, "ownership_known", False):
            return False
        if getattr(metadata, "controls_effective", None) is not True:
            return False
        req_gen = getattr(metadata, "controls_requested_generation", None)
        app_gen = getattr(metadata, "controls_applied_generation", None)
        if not isinstance(req_gen, int) or not isinstance(app_gen, int):
            return False
        return req_gen == app_gen

    def _confirmed_manual_ambient(self, metadata) -> tuple[float | None, float | None, bool]:
        if (
            self._runtime_exposure is None
            or not self._runtime_exposure.is_suppressed
            or not self._metadata_controls_confirmed(metadata)
        ):
            return None, None, False
        explicit_ae = getattr(metadata, "explicit_auto_exposure", None)
        explicit_exp = getattr(metadata, "explicit_exposure", None)
        if explicit_ae is None or explicit_exp is None or abs(float(explicit_ae) - CAMERA_AUTO_EXPOSURE_MANUAL) > 0.01:
            return None, None, False
        exp = float(explicit_exp)
        proxy = (
            compute_ambient_proxy(self._last_bstats.median, exp, baseline_exposure=BASELINE_EXPOSURE)
            if self._last_bstats is not None
            else None
        )
        return proxy, exp, True

    def _emit_ambient_update(
        self, *, ambient_proxy: float | None, explicit_exposure: float | None, suppression_active: bool
    ) -> None:
        self._emit_event(
            {
                "type": "ambient_update",
                "data": {
                    "ambient_proxy": ambient_proxy,
                    "explicit_exposure": explicit_exposure,
                    "suppression_active": bool(suppression_active),
                },
            }
        )

    def _release_runtime_exposure_if_idle(self) -> None:
        if self.needs_frames() or self._runtime_exposure is None:
            return
        was_suppressed = self._runtime_exposure.is_suppressed
        self._exposure_pending_gen = None
        self._exposure_settle_frames = 0
        self._pending_ambient_emit = False
        if not was_suppressed:
            self._runtime_exposure.clear_streaks()
            return
        req = getattr(self._camera, "request_controls", None)
        if callable(req):
            try:
                req(auto_exposure=CAMERA_AUTO_EXPOSURE_ON)
            except Exception:
                logger.warning("runtime exposure release failed on idle teardown", exc_info=True)
        self._emit_ambient_update(ambient_proxy=None, explicit_exposure=None, suppression_active=False)
        self._runtime_exposure.reset()

    def _pre_motion_runtime_exposure_settle(self, metadata, stream_generation: int) -> bool:
        """Resolve pending exposure controls, count down UVC settle frames, and reconcile metadata.

        Returns True when the current frame must be discarded as exposure_settling before motion/glow/warp.
        """
        suppressor = self._runtime_exposure
        if suppressor is None:
            return False

        stream_gen_int = int(stream_generation)
        stream_reconnected = (
            self._last_exposure_stream_gen is not None and stream_gen_int != self._last_exposure_stream_gen
        )
        self._last_exposure_stream_gen = stream_gen_int
        if stream_reconnected:
            if suppressor.inactive_latched:
                suppressor.reset()
            else:
                suppressor.clear_streaks()

        if self._exposure_pending_gen is not None:
            if metadata is None:
                self._exposure_pending_gen = None
            else:
                applied_gen = getattr(metadata, "controls_applied_generation", None)
                ownership_known = bool(getattr(metadata, "ownership_known", False))
                if isinstance(applied_gen, int):
                    if applied_gen < self._exposure_pending_gen:
                        return True
                    self._exposure_pending_gen = None
                    if getattr(metadata, "controls_effective", None) is False:
                        was_suppressed = suppressor.is_suppressed or self._pending_ambient_emit
                        suppressor.mark_controls_ineffective()
                        self._exposure_settle_frames = 0
                        self._pending_ambient_emit = False
                        if was_suppressed:
                            self._emit_ambient_update(
                                ambient_proxy=None, explicit_exposure=None, suppression_active=False
                            )
                        return False
                elif applied_gen is None and ownership_known:
                    return True
                else:
                    # Non-int mock or unknown ownership: never hang or TypeError.
                    self._exposure_pending_gen = None

        if self._exposure_settle_frames > 0:
            self._exposure_settle_frames -= 1
            return True

        # Metadata reconciliation runs only when no step is pending/settling and metadata is confirmed.
        if self._metadata_controls_confirmed(metadata):
            explicit_ae = getattr(metadata, "explicit_auto_exposure", None)
            explicit_exp = getattr(metadata, "explicit_exposure", None)
            if explicit_ae is not None and abs(float(explicit_ae) - CAMERA_AUTO_EXPOSURE_MANUAL) <= 0.01:
                if explicit_exp is not None and not suppressor.is_suppressed:
                    suppressor.seed_suppressed(float(explicit_exp))
                    self._pending_ambient_emit = True
            elif explicit_ae is not None and abs(float(explicit_ae) - CAMERA_AUTO_EXPOSURE_ON) <= 0.01:
                if suppressor.is_suppressed:
                    suppressor.reset()
                    self._pending_ambient_emit = False
                    self._emit_ambient_update(ambient_proxy=None, explicit_exposure=None, suppression_active=False)
        return False

    def _observe_runtime_exposure(self, metadata, now: float) -> bool:
        """Emit deferred post-settle ambient_update and run RuntimeExposureSuppressor.observe().

        Returns True when an exposure transition was initiated and the current trigger frame should be skipped.
        """
        suppressor = self._runtime_exposure
        if suppressor is None or self._last_bstats is None:
            return False

        if self._pending_ambient_emit:
            ambient_proxy, explicit_exposure, suppression_active = self._confirmed_manual_ambient(metadata)
            if suppression_active:
                self._pending_ambient_emit = False
                self._emit_ambient_update(
                    ambient_proxy=ambient_proxy,
                    explicit_exposure=explicit_exposure,
                    suppression_active=True,
                )

        active_color = self._active_expected_color()
        about_to_confirm = (
            self._move_detector.about_to_confirm_for(active_color)
            if isinstance(self._move_detector, MoveDetector)
            else (getattr(self._move_detector, "about_to_confirm", False) is True)
        )
        if (
            self._local_window is not None
            or bool(self._glow_pending)
            or self._hint_gate.holds_moves
            or about_to_confirm
        ):
            return False

        action = suppressor.observe(self._last_bstats, now)
        if action.kind not in ("set_manual", "release_auto"):
            return False

        req = getattr(self._camera, "request_controls", None)
        if not callable(req):
            suppressor.mark_controls_ineffective()
            return False

        if action.kind == "set_manual":
            gen = req(exposure=action.exposure, auto_exposure=action.auto_exposure)
            self._pending_ambient_emit = True
        else:
            gen = req(auto_exposure=action.auto_exposure)
            self._pending_ambient_emit = False
            self._emit_ambient_update(ambient_proxy=None, explicit_exposure=None, suppression_active=False)

        self._exposure_pending_gen = gen if (isinstance(gen, int) and gen > 0) else None
        self._exposure_settle_frames = UVC_SETTLE_FRAMES
        self._invalidate_reference("runtime_exposure")
        self._averager.reset()
        self._motion_filter.reset()
        self._last_raw = None
        self._last_bstats = None
        if self._reference_attempt is not None:
            self._reference_attempt.spent = 0
            self._reference_attempt.not_before = 0.0
        if self._local_confirmation_mode and self._local_bootstrap_state in ("ready", "bootstrap"):
            was_ready = self._local_bootstrap_state == "ready"
            self._local_bootstrap_state = "bootstrap"
            self._local_bootstrap_started = now
            self._local_bootstrap_deadline = now + LOCAL_BOOTSTRAP_SECONDS
            if self._reference_attempt is not None:
                self._reference_attempt.failed_stream = None
                self._reference_attempt.failed_seq = -1
            self._reference_pending_at = now
            if was_ready:
                self._local_exposure_rebootstrap = True
        return True

    def _measure_pending_glow(self, frame: np.ndarray, metadata=None) -> None:
        """Measure each newly lit lamp that is still a bare lamp (no stone on the camera's board there) and
        report it as a led_glow event. The AI's move is already on the expected board while its lamp waits
        for the player, so only the camera's own board decides "bare"."""
        cells, self._glow_pending = self._glow_pending, set()
        ref, geometry, stable = self._glow_ref, self._geometry, self._last_stable_board
        if ref is None or geometry is None or getattr(geometry, "points", None) is None or ref.shape != frame.shape:
            return
        readings = []
        for row, col in sorted(cells):
            if stable is not None and int(stable[row][col]) != EMPTY:
                continue
            result = measure_led_glow(ref, frame, geometry, row, col)
            clipped = 0.0 if result.ok else saturated_in_both_fraction(ref, frame, geometry, row, col)
            readings.append((row, col, result, clipped))
        if not readings:
            return
        # **一次观测只发一个读数。** 补多手时(lag 恢复:`to_place` 里有几手就点几盏)这一批灯全是在
        # 同一帧、同一个亮度下量出来的 —— 它们是一次观测的 N 个样本,不是 N 次观测。原来逐个发出去,
        # 服务端就把同一个偏差修正了 N 遍,每一遍还乘在上一遍改过的亮度上:实测 6 盏 4x 偏亮的读数把
        # 亮度从 1.0 一路打到 0.08 地板(正确答案是 0.5),第 3 盏就已经暗到人看不见灯了。
        # 挑法:有测到灯的就用**最亮的那个干净读数**;全都没测到,就用**最像反光的那个**(过曝比例最高)。
        if any(result.ok for _r, _c, result, _clip in readings):
            row, col, result, clipped = max((r for r in readings if r[2].ok), key=lambda r: r[2].score)
        else:
            row, col, result, clipped = max(readings, key=lambda r: r[3])
        if len(readings) > 1:
            logger.info(
                "led_glow batch of %d, steering on (%s,%s): %s",
                len(readings),
                row,
                col,
                " ".join(
                    f"({r},{c})={'ok' if x.ok else x.reason}:{x.score:.0f}/clip{clip:.3f}" for r, c, x, clip in readings
                ),
            )
        ambient_proxy, explicit_exposure, suppression_active = self._confirmed_manual_ambient(metadata)
        self._emit_event(
            {
                "type": "led_glow",
                "data": {
                    "row": int(row),
                    "col": int(col),
                    "lit_at": self._glow_lit_at,
                    "ok": bool(result.ok),
                    "score": round(float(result.score), 1),
                    "peak": round(float(result.peak), 1),
                    "area": int(result.area),
                    "reason": str(getattr(result, "reason", "") or ""),  # 诊断用,**不**作判据 —— 见下
                    # 反光判据。`reason` 当不了这个判据:白灯纯绿 (0,255,0)、黑灯纯红,BGR 的通道 0(蓝)
                    # 按构造就没有灯信号,必然 peak<PEAK_MIN_ROI 返回 low_signal 且 score=0.0;三通道全失败时
                    # score 全是 0.0,max 返回第一个 ⇒ **reason 恒为蓝通道的 low_signal**。于是反光、手挡住、
                    # 串口掉线、几何锁过期、整帧过曝全读成同一个字符串。真正分得开的是这个数。
                    "clipped": round(float(clipped), 4),
                    "ambient_proxy": ambient_proxy,
                    "explicit_exposure": explicit_exposure,
                    "suppression_active": suppression_active,
                },
            }
        )

    def _active_extractor(self) -> BoardStateExtractor:
        """Margin-aware extractor for the geometry-lock warp; plain (border 0) for BoardFinder."""
        return self._state_extractor_locked if self._geometry is not None else self._state_extractor

    def _log_board_delta(self, before, after, detections, w: int, h: int) -> None:
        """One INFO line per stable-board change: which cells appeared/vanished and what the
        detector actually saw nearby — turns 'why did my stone drop?' into reading a log line.

        Each cell carries its nearest detection as
        <class><conf>@<distance> pl<shift>[*] (<fy_raw>,<fx_raw>)>(<fy>,<fx>): shift is how far the
        parallax correction moved it (cells; 0.00 when off), a * means the correction changed which
        intersection it rounds to — "this move was rescued by parallax" — and the coordinate pair is the
        raw -> corrected continuous (row, col) position (prd P2). The leading (r,c)<colour> token is
        unchanged: vision-recognition-stability §7 greps it."""
        pts = self._active_extractor().parallax_points(detections, img_w=w, img_h=h)
        names = {0: "B", 1: "W", 2: "R", 3: "G"}

        def near(r, c):
            best = None
            for fy_raw, fx_raw, fy, fx, cls, conf in pts:
                d = ((fy - r) ** 2 + (fx - c) ** 2) ** 0.5
                if best is None or d < best[0]:
                    best = (d, cls, conf, fy_raw, fx_raw, fy, fx)
            if best is None or best[0] > 1.0:
                return "none"
            d, cls, conf, fy_raw, fx_raw, fy, fx = best
            shift = ((fy - fy_raw) ** 2 + (fx - fx_raw) ** 2) ** 0.5
            rescued = (int(round(fy_raw)), int(round(fx_raw))) != (int(round(fy)), int(round(fx)))
            return (
                f"{names.get(cls, '?')}{conf:.2f}@{d:.2f} pl{shift:.2f}{'*' if rescued else ''} "
                f"({fy_raw:.2f},{fx_raw:.2f})>({fy:.2f},{fx:.2f})"
            )

        sym = {1: "B", 2: "W"}
        added = [
            f"({r},{c}){sym.get(int(after[r][c]), '?')}~{near(int(r), int(c))}"
            for r, c in zip(*np.where((before != after) & (after != 0)))
        ]
        removed = [
            f"({r},{c}){sym.get(int(before[r][c]), '?')}~{near(int(r), int(c))}"
            for r, c in zip(*np.where((before != after) & (after == 0)))
        ]
        logger.info("board delta: +%s -%s", added or "[]", removed or "[]")

    def _active_expected_color(self, local_window: _LocalWindow | None = None) -> int | None:
        window = local_window if local_window is not None else self._local_window
        return window.expected_color if window is not None else self._expected_color

    def _promote_stuck_stone(
        self,
        detections,
        w: int,
        h: int,
        stable_board,
        masked,
        *,
        expected_color: int | None = None,
        _use_active: bool = True,
    ) -> None:
        """Feed sub-add candidates to the promoter; emit ambiguous_stone on a hit.

        Candidates: highest detection per cell that is below the add threshold, on a
        cell empty in BOTH the stable and expected boards, and not an LED-masked cell."""
        if isinstance(self._move_detector, MoveDetector) and self._move_detector.in_conflict:
            return
        active_color = self._active_expected_color() if _use_active and expected_color is None else expected_color
        top = self._active_extractor().cell_top(detections, img_w=w, img_h=h)
        candidates = filter_promoter_candidates(
            top,
            add_threshold=self._add_threshold,
            stable_board=stable_board,
            expected_board=self._expected_np,
            masked=masked,
            expected_color=active_color,
            ref_disagree=self._ref_disagree,
        )
        hit = self._promoter.step(candidates)
        if hit is None:
            return
        r, c, class_id, conf = hit
        self._queue_move_event(
            {
                "type": "ambiguous_stone",
                "data": {"row": int(r), "col": int(c), "color": int(class_id) + 1, "confidence": round(float(conf), 3)},
            }
        )
        self._maybe_schedule_debug_dump(
            "ambiguous_stone", row=int(r), col=int(c), color=int(class_id) + 1, reason="sub_add_promotion"
        )
        logger.info("ambiguous promotion: sustained sub-add stone at (%d,%d) conf=%.2f", r, c, conf)

    def _brightness_log(self) -> str:
        if self._last_bstats is None:
            return ""
        return f"bright={self._last_bstats.median:.0f}(clip={self._last_bstats.clip_frac * 100:.1f}%)"

    def set_observer(self, callback, interval: float = 0.5) -> None:
        """Attach (or with None detach) a read-only per-batch observer, emitted at most once per interval."""
        self._observer_interval = float(interval)
        self._observer_last = 0.0
        self._observer = callback

    def set_event_notify(self, callback: Callable[[], None] | None) -> None:
        """Register a thread-safe wakeup callback invoked whenever an event is queued."""
        self._on_event_notify = callback

    def _emit_observation(self, observer, snapshot: dict) -> None:
        try:
            observer(snapshot)
        except Exception:  # an observer bug must never stop recognition
            logger.exception("vision diagnostic observer failed")

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="vision-inprocess")
        self._thread.start()
        logger.info("In-process vision adapter started")

    @staticmethod
    def _dump_enabled() -> bool:
        return os.path.exists(DUMP_FLAG) or os.getenv("KATRAIN_VISION_DUMP", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

    def _record_dump_frame(
        self,
        *,
        observation_seq: int,
        frame_seq: int | None,
        exposure_ok: bool,
        motion_still: bool,
        board_detected: bool,
        delta_count: int,
        pending_move: tuple[int, int, int] | None,
        detections: list | None = None,
        observed_board: np.ndarray | None = None,
        raw_warped: np.ndarray | None = None,
        raw_frame: np.ndarray | None = None,
    ) -> None:
        if not self._dump_enabled():
            if self._dump_ring:
                self._dump_ring.clear()
            return
        src_img = raw_warped if raw_warped is not None else raw_frame
        self._dump_ring.append(
            {
                "observation_seq": int(observation_seq),
                "stream_generation": int(self._last_camera_stream_generation),
                "frame_seq": int(frame_seq) if frame_seq is not None else None,
                "ts": time.time(),
                "exposure_ok": bool(exposure_ok),
                "motion_still": bool(motion_still),
                "board_detected": bool(board_detected),
                "delta_count": int(delta_count),
                "pending_move": tuple(int(x) for x in pending_move) if pending_move is not None else None,
                "detections": [
                    {
                        "cls": int(d.class_id),
                        "conf": round(float(d.confidence), 3),
                        "xc": round(float(d.x_center), 1),
                        "yc": round(float(d.y_center), 1),
                    }
                    for d in (detections or ())
                ],
                "observed_board": observed_board.tolist() if observed_board is not None else None,
                "image": src_img.copy() if src_img is not None else None,
            }
        )

    def _ensure_dump_worker(self) -> None:
        with self._dump_lock:
            if self._dump_thread is not None and self._dump_thread.is_alive():
                return
            self._dump_thread = threading.Thread(target=self._dump_writer_loop, daemon=True, name="vision-dump")
            self._dump_thread.start()

    def _stop_dump_worker(self, timeout: float = 2.0) -> None:
        with self._dump_lock:
            thread = self._dump_thread
        if thread is None or not thread.is_alive():
            return
        with self._dump_cv:
            try:
                self._dump_queue.put_nowait(None)
            except queue.Full:
                try:
                    dropped = self._dump_queue.get_nowait()
                    if dropped is not None:
                        self._dump_pending = max(0, self._dump_pending - 1)
                except queue.Empty:
                    pass
                try:
                    self._dump_queue.put_nowait(None)
                except queue.Full:
                    pass
        thread.join(timeout=timeout)

    def flush_debug_dumps(self, timeout: float = 5.0) -> None:
        """Wait until queued background debug dumps finish writing."""
        with self._dump_cv:
            self._dump_cv.wait_for(lambda: self._dump_pending == 0, timeout=max(0.0, timeout))

    def _dump_writer_loop(self) -> None:
        while True:
            job = self._dump_queue.get()
            if job is None:
                break
            try:
                self._write_debug_dump(job)
            finally:
                with self._dump_cv:
                    self._dump_pending = max(0, self._dump_pending - 1)
                    self._dump_cv.notify_all()

    def _write_debug_dump(self, job: dict[str, Any]) -> None:
        try:
            base_dir = DUMP_DIR
            os.makedirs(base_dir, exist_ok=True)
            tag = f"{int(job['ts'] * 1000):013d}_{job['event']}_{uuid.uuid4().hex[:6]}"
            dump_path = os.path.join(base_dir, tag)
            os.makedirs(dump_path, exist_ok=True)
            frames_meta = []
            for idx, item in enumerate(job.get("frames", [])[-DUMP_MAX_FRAMES:]):
                entry = {k: v for k, v in item.items() if k != "image"}
                img = item.get("image")
                if img is not None:
                    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
                    if ok:
                        fname = f"frame_{idx:02d}_seq{entry.get('observation_seq', 0)}.jpg"
                        with open(os.path.join(dump_path, fname), "wb") as f:
                            f.write(buf.tobytes())
                        entry["image_file"] = fname
                frames_meta.append(entry)
            meta = {
                "event": job["event"],
                "ts": job["ts"],
                "details": job.get("details", {}),
                "diag_ring": job.get("diag_ring", []),
                "frames": frames_meta,
            }
            with open(os.path.join(dump_path, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2, default=str)
            entries = sorted(name for name in os.listdir(base_dir) if os.path.isdir(os.path.join(base_dir, name)))
            excess = len(entries) - DUMP_MAX_DIRS
            for old_name in entries[: max(0, excess)]:
                shutil.rmtree(os.path.join(base_dir, old_name), ignore_errors=True)
        except Exception:
            logger.warning("vision debug dump failed", exc_info=True)

    def _maybe_schedule_debug_dump(self, event_name: str, **details: Any) -> None:
        if not self._dump_enabled():
            return
        self._ensure_dump_worker()
        job = {
            "event": event_name,
            "ts": time.time(),
            "details": dict(details),
            "diag_ring": list(self._diag_ring),
            "frames": list(self._dump_ring)[-DUMP_MAX_FRAMES:],
        }
        with self._dump_cv:
            try:
                self._dump_queue.put_nowait(job)
                self._dump_pending += 1
            except queue.Full:
                logger.debug("vision dump queue full; dropping %s", event_name)

    def stop(self) -> None:
        self._running = False
        self._usb_requested.clear()
        if self._thread:
            self._thread.join(timeout=5)
        self._stop_dump_worker(timeout=2.0)
        if self._owns_camera:
            self._camera.close()

    def send_command(self, cmd: WorkerCommand) -> None:
        self._cmd_queue.put(cmd)

    def begin_usb_recovery(self, timeout=2.0) -> bool:
        # Never treat enqueueing a command as quiescence: only _loop may ACK.
        with self._usb_lock:
            self._usb_ack.clear()
            self._usb_requested.set()
        if self._usb_ack.wait(max(0.0, timeout)):
            return True
        with self._usb_lock:
            self._usb_requested.clear()
            self._usb_ack.clear()
        return False

    def end_usb_recovery(self) -> None:
        with self._usb_lock:
            self._usb_resumed_at = time.monotonic()
            self._usb_requested.clear()
            self._usb_ack.clear()

    def _usb_boundary(self) -> bool:
        with self._usb_lock:
            if not self._usb_requested.is_set():
                return False
            if not self._usb_ack.is_set():
                # Commands accepted before the request must settle before the
                # old window is retired; none can resurrect it after the ACK.
                self._drain_commands()
                self._local_window = None
                self._reset_local_accumulators()
                self._sync.invalidate_confirmed_move()
                # Retire frame-derived streaks while preserving expected, the
                # current setup target and authoritative capture obligations.
                self._sync._claimed_points.clear()
                self._sync._mismatch_board = None
                self._sync._mismatch_count = 0
                self._sync._missing_since.clear()
                self._sync._degraded_timer_start = None
                self._sync._degraded_recovery_start = None
                self._last_raw = None
                self._last_ref_gray = None
                self._glow_ref = None
                self._glow_pending.clear()
                if self._expected_np is not None:
                    self._move_detector.force_sync(self._expected_np)
                while True:
                    try:
                        self._event_queue.get_nowait()
                    except queue.Empty:
                        break
                with self._preview_lock:
                    self._preview_jpeg = None
                self._usb_waiting_fresh = True
                self._frame_usable = False
                self._frame_unusable_reason = "usb_recovery"
                self._last_published_board = None
                self._publish_status(None)
                self._usb_ack.set()
            return True

    def get_event(self, timeout: float = 0) -> Any | None:
        try:
            return self._event_queue.get(timeout=timeout) if timeout > 0 else self._event_queue.get_nowait()
        except queue.Empty:
            return None

    def get_status(self) -> WorkerStatus | None:
        return self._status

    def get_preview_jpeg(self) -> bytes | None:
        with self._preview_lock:
            jpeg = self._preview_jpeg
            self._preview_jpeg = None
            return jpeg

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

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

    def _reset_local_accumulators(self, *, reset_motion=True) -> None:
        self._averager.reset()
        if reset_motion:
            self._motion_filter.reset()
        self._prev_observed_board = None
        self._last_stable_board = None
        self._last_published_board = None
        self._clear_conf_maps()
        self._conf_peak.observe(None, {})
        self._ambig_last_emit.clear()
        self._clear_suppressed_pending_illegal()
        self._clear_conflict_state()
        self._promoter.reset()
        for extractor in (self._state_extractor, self._state_extractor_locked):
            extractor._color_flip_streak.clear()
            extractor._color_flip_released.clear()

    @property
    def _game_active(self) -> bool:
        return self._bound and not self._game_over

    def _emit_event(self, event) -> None:
        if isinstance(event, dict):
            event = {**event, "binding_epoch": self._binding_epoch if self._game_active else 0}
            if not self._game_active:
                event["sessionless"] = True
        self._event_queue.put(event)
        notify = self._on_event_notify
        if callable(notify):
            try:
                notify()
            except Exception:
                pass

    def _queue_move_event(self, event: dict) -> None:
        if self._local_confirmation_mode:
            if self._local_window is not None and event.get("type") == "ambiguous_stone":
                data = event["data"]
                self._local_window.ambiguous_points.add((int(data["row"]), int(data["col"])))
            return
        self._emit_event(event)

    def _expire_local_activity(self, now: float) -> None:
        if self._local_bootstrap_state == "bootstrap" and now >= self._local_bootstrap_deadline:
            self._local_bootstrap_state = "unavailable"
            self._local_exposure_rebootstrap = False
        if self._local_window is not None and now >= self._local_window.deadline_monotonic:
            self._local_window = None
            if self._expected_np is not None:
                self._move_detector.force_sync(self._expected_np)

    def _loop(self) -> None:
        if self._owns_camera and not self._camera.open():
            logger.error("Failed to open camera")

        target_interval = 1.0 / self._config.get("capture_fps", 8)

        was_idle = False  # 只在真的空闲过一轮之后才需要清累积;启动时它本来就是空的
        while self._running:
            loop_start = time.monotonic()
            if self._usb_boundary():
                # Also suppress monitor, local windows and preview processing.
                self._frame_usable = False
                self._frame_unusable_reason = "usb_recovery"
                self._last_published_board = None
                self._publish_status(None)
                time.sleep(0.01)
                continue
            self._drain_commands()
            self._expire_local_activity(loop_start)

            if not self.needs_frames():
                # 启动器、菜单、屏幕对弈:不读帧、不做图像处理,只照常上报状态(左栏「摄像头已连接」
                # 与守卫的 recognition_ready 都读它)。RK3562 实测这条循环空转时占 katrain 的 35%。
                self._frame_usable = False
                self._frame_unusable_reason = "idle"
                self._last_published_board = None
                self._publish_status(None)
                was_idle = True
                time.sleep(IDLE_POLL_S)
                continue
            if was_idle:
                was_idle = False
                # 空闲之前攒下的观测不能和现在的画面混在一起投票。
                self._averager.reset()
                self._motion_filter.reset()
                self._consecutive_none_frames = 0
                self._last_raw = None
                self._last_bstats = None
                if self._runtime_exposure is not None:
                    self._runtime_exposure.clear_streaks()
            tr = _FrameTrace(loop_start) if os.path.exists(TRACE_FLAG) else None

            observer = self._observer
            frame, camera_seq, camera_ts, stream_generation, metadata = read_camera_frame(self._camera)
            if self._usb_waiting_fresh:
                if frame is not None and (camera_ts is None or camera_ts > self._usb_resumed_at):
                    self._usb_waiting_fresh = False
                else:
                    frame = None
            if frame is not None and camera_seq is not None:
                identity = (int(stream_generation), int(camera_seq))
                if identity == self._last_camera_identity:
                    if self._local_window is not None:
                        self._local_window.reset_lighting()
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
                self._last_published_board = None
                self._publish_status(None)
                time.sleep(0.01)
                continue
            emit = observer is not None and loop_start - self._observer_last >= self._observer_interval
            board_detected = False
            observed_board = None
            mean_confidence = 0.0
            if tr:
                tr.mark("read")

            local_inference = True
            local_active = False
            local_exposure = None
            if self._local_confirmation_mode and not self._hint_gate.holds_moves:
                window = self._local_window
                local_active = window is not None or self._local_bootstrap_state == "bootstrap"
                local_inference = local_active
                if local_active:
                    after = window.opened_monotonic if window is not None else self._local_bootstrap_started
                    last_seq = window.last_camera_seq if window is not None else self._local_last_camera_seq
                    local_inference = bool(
                        camera_seq is not None
                        and camera_ts is not None
                        and camera_ts > after
                        and camera_seq > last_seq
                        and (window is None or camera_ts > window.last_camera_ts)
                    )
                    if local_inference:
                        self._local_last_camera_seq = int(camera_seq)
                        if window is not None:
                            window.last_camera_seq = int(camera_seq)
                            window.last_camera_ts = float(camera_ts)
                            window.ambiguous_points.clear()
                    elif window is not None:
                        window.reset_lighting()

            self._reference_source = None
            motion_stable = False
            if frame is not None:
                self._consecutive_none_frames = 0
                if self._pre_motion_runtime_exposure_settle(metadata, stream_generation):
                    self._averager.reset()
                    self._motion_filter.reset()
                    self._last_raw = None
                    self._last_bstats = None
                    self._clear_reference_source()
                    if self._local_window is not None:
                        self._local_window.reset_lighting()
                    self._frame_usable = False
                    self._frame_unusable_reason = "exposure_settling"
                    self._last_published_board = None
                    self._publish_status(None)
                    elapsed = time.monotonic() - loop_start
                    if target_interval > elapsed:
                        time.sleep(target_interval - elapsed)
                    continue
            if frame is not None and (not local_active or local_inference):
                motion_stable = self._motion_is_stable(frame)
            if frame is None or not motion_stable:
                self._clear_reference_source()
            if self._local_window is not None and (frame is None or not motion_stable):
                self._local_window.reset_lighting()
            if (
                self._glow_pending
                and frame is not None
                and motion_stable
                and (
                    self._hint_glow_shown_at is None or (camera_ts is not None and camera_ts > self._hint_glow_shown_at)
                )
            ):
                if self._glow_wait > 0:
                    self._glow_wait -= 1
                else:
                    self._measure_pending_glow(frame, metadata=metadata)
            if tr:
                tr.mark("motion")
                tr.note(f"still={int(motion_stable)} {self._motion_diagnostic()}")

            if motion_stable:
                warped, found = self._warp_frame(frame)
                if tr:
                    tr.mark("warp")
                if found and warped is not None:
                    board_detected = True
                    h, w = warped.shape[:2]
                    window = self._local_window if not self._hint_gate.holds_moves else None
                    # Meter the raw warped frame (pre-average, pre-CLAHE) for diagnostic logging.
                    self._last_bstats = meter_brightness(warped)
                    if self._observe_runtime_exposure(metadata, time.monotonic()):
                        self._frame_usable = False
                        self._frame_unusable_reason = "exposure_settling"
                        self._last_published_board = None
                        self._publish_status(None)
                        elapsed = time.monotonic() - loop_start
                        if target_interval > elapsed:
                            time.sleep(target_interval - elapsed)
                        continue
                    if window is not None and local_inference:
                        _ok, light_reason, light_stats = check_frame_exposure(warped)
                        # Real camera owners use None while runtime controls are unknown/pending.
                        # Cameras without a controls interface retain the AE-off compatibility path.
                        controls_pending = (
                            callable(getattr(self._camera, "request_controls", None))
                            and getattr(self._camera, "controls_effective", None) is None
                        )
                        local_exposure = window.observe_lighting(light_reason, light_stats, camera_ts, controls_pending)
                        if light_reason is not None or controls_pending:
                            # No board can be trusted here. Clear the candidate on the first bad
                            # frame and send honest lighting-only evidence before board inference.
                            window.candidate = None
                            window.raw_voted = window.raw_observed = window.gray = None
                            window.ambiguous_points.clear()
                            self._reset_local_accumulators(reset_motion=False)
                            if self._expected_np is not None:
                                self._move_detector.force_sync(self._expected_np)
                            self._observation_seq += 1
                            self._emit_event(
                                LocalWindowObservation(
                                    token=window.token,
                                    board=[],
                                    observation_seq=self._observation_seq,
                                    camera_seq=int(camera_seq),
                                    camera_ts=float(camera_ts),
                                    session_id=self._local_confirmation_session_id,
                                    exposure=local_exposure,
                                )
                            )
                            self._frame_usable = False
                            self._frame_unusable_reason = "exposure"
                            self._last_published_board = None
                            self._maybe_send_preview(warped)
                            self._publish_status(None)
                            self._last_raw = frame
                            elapsed = time.monotonic() - loop_start
                            if target_interval > elapsed:
                                time.sleep(target_interval - elapsed)
                            continue
                    if not local_inference:
                        # Camera reads, motion and geometry remain live between turns.
                        # No average, reference capture or model inference runs while idle.
                        self._frame_usable = False
                        self._frame_unusable_reason = "idle"
                        self._last_published_board = None
                        self._maybe_send_preview(warped)
                        self._publish_status(None)
                        self._last_raw = frame
                        elapsed = time.monotonic() - loop_start
                        if target_interval > elapsed:
                            time.sleep(target_interval - elapsed)
                        continue
                    # Reference-frame check runs on the warped frame BEFORE the averager and BEFORE
                    # CLAHE -- see to_gray's docstring for why either one would break it.
                    # The user's "not a move" label and baipu monitor both use these unenhanced pixels.
                    want_gray = (
                        (self._ref_mode != "off" or self._denied or self._pending_denials or self._denial_unlit_wait)
                        and (self._game_active or self._monitor)
                        and (not self._paused or self._local_confirmation_mode)
                    )
                    self._observe_reference_source(warped, metadata)
                    ref_gray = (
                        (self._reference_source.gray if self._reference_source is not None else to_gray(warped))
                        if want_gray
                        else None
                    )
                    if ref_gray is not None:
                        self._last_ref_gray = ref_gray
                        self._consume_pending_denials(ref_gray)
                    single_frame_unaveraged = isinstance(self._averager, FrameAverager) and self._averager.n <= 1
                    raw_warped = warped if single_frame_unaveraged else warped.copy()
                    pure_warped = raw_warped if emit else None
                    exposure_ok = check_frame_exposure(raw_warped)[0] if self._geometry is not None else True
                    _t_enh = time.monotonic()
                    if not single_frame_unaveraged:
                        warped = (
                            self._averager.add(warped, ident=camera_seq)
                            if observer is not None or self._local_confirmation_mode
                            else self._averager.add(warped)
                        )
                    if tr:
                        tr.mark("avg")
                    warped = enhance_for_inference(warped, self._enhance_mode)
                    _enh_ms = (time.monotonic() - _t_enh) * 1000
                    if tr:
                        tr.mark("clahe")
                    _t_inf = time.monotonic()
                    nms_detections = None
                    if emit and hasattr(self._detector, "detect_observed"):
                        nms_detections, all_detections = self._detector.detect_observed(warped)
                    else:
                        all_detections = self._detector.detect(warped)
                    raw_frame_detections = list(all_detections)
                    _infer_ms = (time.monotonic() - _t_inf) * 1000
                    # A stone's shadow boxed a second time (side light) is dropped before the keep/sustain split,
                    # so no consumer -- board assignment, the sustain tier, the ambiguous-move promoter -- sees it.
                    _n_boxes = len(all_detections)
                    extractor = self._active_extractor()
                    all_detections = extractor.drop_shadow_boxes(all_detections, w, h)
                    _shadow_dropped = _n_boxes - len(all_detections)
                    self._shadow_dropped_since_log += _shadow_dropped
                    # Sustain-tier detections (below keep) reach board assignment only on stones the game
                    # has played (_game_stone_sustain), plus the board-delta diagnostic and the preview;
                    # every other consumer sees exactly what it saw before the tier existed.
                    detections = [d for d in all_detections if d.confidence >= self._keep_threshold]
                    if tr:
                        tr.mark("detect")
                        pre, npu, post = getattr(
                            getattr(self._detector, "backend_impl", None), "last_timing_ms", (0.0, 0.0, 0.0)
                        )
                        tr.note(
                            f"det[pre={pre:.0f} npu={npu:.0f} post={post:.0f}] boxes={len(all_detections)} "
                            f"shadow={_shadow_dropped} keep={len(detections)} "
                            f"avgN={len(getattr(self._averager, '_frames', ()))}"
                        )
                    self._frame_count += 1
                    if self._frame_count % 30 == 0:
                        _mc = (sum(d.confidence for d in detections) / len(detections)) if detections else 0.0
                        logger.info(
                            "vision: %d stones, mean_conf=%.2f, shadow=%d, %s motion=%s enh=%.0fms infer=%.0fms, "
                            "bound=%s paused=%s geom=%s",
                            len(detections),
                            _mc,
                            self._shadow_dropped_since_log,
                            self._brightness_log(),
                            self._motion_diagnostic(),
                            _enh_ms,
                            _infer_ms,
                            self._bound,
                            self._paused,
                            self._geometry is not None,
                        )
                        self._shadow_dropped_since_log = 0
                    masked = None
                    if self._masked_lit_points:
                        exp = self._expected_np
                        masked = {p for p in self._masked_lit_points if exp is None or int(exp[p[0]][p[1]]) == 0}
                    if self._hint_gate.holds_moves:
                        self._hint_gate.observe_stones(
                            extractor.cell_confidences(detections, img_w=w, img_h=h),
                            self._expected_np,
                            threshold=self._keep_threshold,
                        )
                    weak = [d for d in all_detections if d.confidence < self._keep_threshold]
                    sustained = self._game_stone_sustain(weak, w, h)
                    if isinstance(extractor, BoardStateExtractor):
                        observed_board, assignments = extractor.detections_to_board_detailed(
                            detections + sustained,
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
                            detections + sustained,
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

                    # 2-frame per-cell voting (ported from worker.py): a cell may only
                    # change when two consecutive frames agree; disagreement holds the
                    # last stable value, absorbing single-frame flicker.
                    if self._prev_observed_board is not None and self._last_stable_board is not None:
                        stable_board = np.where(
                            observed_board == self._prev_observed_board, observed_board, self._last_stable_board
                        )
                    else:
                        stable_board = observed_board
                    if self._last_stable_board is not None and not np.array_equal(
                        stable_board, self._last_stable_board
                    ):
                        self._log_board_delta(self._last_stable_board, stable_board, all_detections, w, h)
                    raw_observation = observed_board  # pre-vote, needed by the capture guard
                    self._prev_observed_board = observed_board
                    self._last_stable_board = stable_board
                    if tr:
                        tr.mark("assign")
                    # 「不是落子」先于参考帧生效,而且**也喂给拍参考的那一步**。这是关键:
                    # 拍新参考要求「读数 == 对局记录」,假阳性在场时这条永远不成立 ⇒ 参考帧再也
                    # 更新不了(09-24 现场那个「放行之后就死循环」的形状)。用户否认之后把那一格
                    # 按空处理,参考帧立刻就能重拍 —— 新参考把这团反光拍进照片、地图记它是空,
                    # 新照片仍必须经过独立的未平均见证,否认标签不能替代照片见证。
                    denied_cells = self._live_denials(ref_gray)
                    denied_stable = self._mask_denied(stable_board, denied_cells)
                    denied_observation = self._mask_denied(raw_observation, denied_cells)
                    self._observe_candidate_board(denied_stable, denied_observation)
                    current_raw_detections = (
                        raw_frame_detections
                        if (
                            single_frame_unaveraged
                            and self._reference_source is not None
                            and ref_gray is not None
                            and np.array_equal(ref_gray, self._reference_source.gray)
                        )
                        else None
                    )
                    observed_board = self._reference_check(
                        denied_stable,
                        ref_gray,
                        raw_observed=raw_observation,
                        confidences=conf_map,
                        raw_detections=current_raw_detections,
                    )
                    self._prune_suppressed_pending_illegal(observed_board)
                    self._maybe_capture_reference(
                        denied_stable,
                        denied_observation,
                        ref_gray,
                        raw_detections=current_raw_detections,
                    )
                    if self._local_confirmation_mode and self._local_bootstrap_state == "bootstrap":
                        if self._reference is not None:
                            self._local_bootstrap_state = "ready"
                            self._local_exposure_rebootstrap = False
                    local_window = window
                    active_expected_color = (
                        local_window.expected_color if local_window is not None else self._expected_color
                    )
                    if local_window is not None:
                        local_window.raw_voted = denied_stable.copy()
                        local_window.raw_observed = denied_observation.copy()
                        local_window.gray = ref_gray
                        local_window.vetoing = self._ref_vetoing
                        local_window.lit = bool(self._lit_points)
                    if tr:
                        tr.mark("refchk")
                    self._observation_seq += 1
                    if emit:
                        self._observer_last = loop_start
                        kept = {id(d) for d in detections}
                        held = {id(d) for d in sustained}
                        self._emit_observation(
                            observer,
                            {
                                "kind": "batch",
                                "observation_seq": self._observation_seq,
                                "observed_monotonic": time.monotonic(),
                                "camera_seq": camera_seq,
                                "camera_ts": camera_ts,
                                "raw": frame.copy(),
                                "pure_warped": pure_warped,
                                "input": warped.copy(),
                                "contributors": (
                                    (camera_seq,)
                                    if single_frame_unaveraged
                                    else tuple(getattr(self._averager, "contributors", ()))
                                ),
                                "nms": nms_detections,
                                "filtered": [
                                    (d, "keep" if id(d) in kept else "sustain" if id(d) in held else "below")
                                    for d in all_detections
                                ],
                                "img_w": w,
                                "img_h": h,
                                "projection": diagnostic_projection(extractor, all_detections, w, h),
                                "assigned": np.array(raw_observation, copy=True),
                                "published": np.array(observed_board, copy=True),
                                "geometry": self._geometry,
                                "reference_mode": self._ref_mode,
                                "bound": self._bound,
                                "monitor": self._monitor,
                            },
                        )

                    # Confident-empty reads score 1.0 (our helper), so the tsumego "clear board" step
                    # doesn't rot into DEGRADED (which would skip the setup check and wedge clearing).
                    mean_confidence = mean_detection_confidence(detections)

                    pending_sync_events = []
                    setup_active = self._setup_active()
                    sync_should_run = (
                        not self._local_confirmation_mode
                        and not self._hint_gate.holds_moves
                        and should_feed_sync(
                            self._game_active,
                            self._monitor or setup_active,
                            self._paused,
                        )
                        and should_feed_sync_frame(frame is not None, motion_stable)
                    )
                    sync_should_recover_paused = (
                        not self._local_confirmation_mode
                        and not self._hint_gate.holds_moves
                        and should_recover_sync_while_paused(
                            self._game_active,
                            self._monitor or setup_active,
                            self._paused,
                            self._sync.state.value,
                        )
                        and should_feed_sync_frame(frame is not None, motion_stable)
                    )
                    exempt_cells: set[tuple[int, int]] = set()
                    if sync_should_run or (sync_should_recover_paused and exposure_ok):
                        md = self._move_detector
                        if self._expected_np is not None and observed_board is not None:
                            cand_cells = [
                                (int(r), int(c), int(observed_board[r, c]))
                                for r, c in zip(*np.where((self._expected_np == EMPTY) & (observed_board != EMPTY)))
                            ]
                            if isinstance(md, MoveDetector):
                                pm = md.leader_for(active_expected_color)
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
                            self._move_detector.force_sync(observed_board)
                            self._clear_suppressed_pending_illegal()
                    elif sync_should_recover_paused:
                        recover_fn = getattr(self._sync, "recover_while_paused", None)
                        if callable(recover_fn):
                            if exposure_ok:
                                raw = recover_fn(
                                    observed_board=observed_board,
                                    mean_confidence=mean_confidence,
                                    board_detected=True,
                                    legal_capture_exempt=exempt_cells or None,
                                )
                            else:
                                raw = recover_fn(
                                    observed_board=None,
                                    mean_confidence=0.0,
                                    board_detected=False,
                                )
                            pending_sync_events = list(raw) if isinstance(raw, (list, tuple)) else []
                    if any(evt.type == SyncEventType.SYNCED for evt in pending_sync_events):
                        self._clear_suppressed_pending_illegal()

                    sync_state_val = self._sync.state.value
                    self._frame_usable = bool(
                        board_detected
                        and not self._paused
                        and motion_stable
                        and exposure_ok
                        and sync_state_val not in ("board_lost", "degraded")
                    )
                    if self._frame_usable:
                        self._frame_unusable_reason = ""
                        self._last_published_board = observed_board.copy() if observed_board is not None else None
                    elif not exposure_ok:
                        self._frame_unusable_reason = "exposure"
                        self._last_published_board = None
                    elif sync_state_val == "board_lost":
                        self._frame_unusable_reason = "board_lost"
                        self._last_published_board = None
                    elif sync_state_val == "degraded":
                        self._frame_unusable_reason = "degraded"
                        self._last_published_board = None
                    elif self._paused:
                        self._frame_unusable_reason = "paused"
                    delta_count = (
                        int(np.count_nonzero(observed_board != self._expected_np))
                        if observed_board is not None and self._expected_np is not None
                        else 0
                    )
                    is_real_md_diag = isinstance(self._move_detector, MoveDetector)
                    diag_pending = self._move_detector.leader_for(active_expected_color) if is_real_md_diag else None
                    record_diag_frame(
                        self._diag_ring,
                        observation_seq=self._observation_seq,
                        stream_generation=self._last_camera_stream_generation,
                        frame_seq=camera_seq,
                        exposure_ok=exposure_ok,
                        motion_still=motion_stable,
                        delta_count=delta_count,
                        pending_move=diag_pending,
                    )
                    self._record_dump_frame(
                        observation_seq=self._observation_seq,
                        frame_seq=camera_seq,
                        exposure_ok=exposure_ok,
                        motion_still=motion_stable,
                        board_detected=board_detected,
                        delta_count=delta_count,
                        pending_move=diag_pending,
                        detections=all_detections,
                        observed_board=observed_board,
                        raw_warped=raw_warped,
                        raw_frame=frame,
                    )
                    claimed_this_frame: tuple[int, int, int] | None = None
                    ambig_diverted_this_frame: tuple[int, int, int] | None = None
                    active_pending_after: tuple[int, int, int] | None = None
                    md_in_conflict = False

                    # Outer gate = our monitor/armed/paused gate (subsumes develop's `not self._paused`).
                    # bound → develop's confidence-gated game pipeline (ambiguous dialog / ConfirmedMove);
                    # monitor (physical tsumego) → our move_event dict, no ambiguous dialog (the tsumego
                    # frontend consumes move_confirmed).
                    if local_window is not None or (
                        self._frame_usable
                        and self._sync.has_confirmed_move is not True
                        and not self._local_confirmation_mode
                        and not self._hint_gate.holds_moves
                        and should_detect_moves(
                            self._game_active, self._monitor, self._paused, self._move_armed, sync_state_val
                        )
                    ):
                        is_real_md = isinstance(self._move_detector, MoveDetector)
                        is_real_peak = isinstance(self._conf_peak, PendingConfidencePeak)
                        pending_before = (
                            self._move_detector.leader_for(active_expected_color)
                            if is_real_md
                            else self._move_detector.pending_move
                        )
                        self._conf_peak.observe(pending_before, color_conf_map or conf_map)
                        pending_peak = self._conf_peak.peak_for(pending_before)
                        fast = pending_peak is not None and pending_peak >= self._fast_confirm_confidence
                        candidate_sightings = (
                            self._move_detector.count_for(active_expected_color)
                            if is_real_md
                            else self._move_detector.count
                        )
                        selected_required_frames = (
                            self._fast_confirm_frames if fast else self._move_detector.consistency_frames
                        )
                        prior_conflict_id = self._active_conflict_id
                        detect_ignore = merge_claimed_ignore_cells(masked, self._sync, monitor=self._monitor)
                        if is_real_md:
                            unvoted_veto = compute_unvoted_veto_cells(
                                denied_observation, observed_board, self._move_detector.prev_board
                            )
                            spill_cells = {cell for cell, a in assignments.items() if a.is_spilled}
                            move_result = self._move_detector.detect_new_move(
                                observed_board,
                                ignore_cells=detect_ignore,
                                required_frames=self._fast_confirm_frames if fast else None,
                                expected_color=active_expected_color,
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
                                    if conflict_cands != self._active_conflict_candidates:
                                        self._active_conflict_candidates = conflict_cands
                                        self._active_conflict_id = uuid.uuid4().hex
                                        self._queue_move_event(
                                            build_move_conflict_event(
                                                self._active_conflict_id,
                                                conflict_cands,
                                                expected_node_id=self._expected_node_id,
                                                binding_epoch=getattr(self, "_binding_epoch", 0),
                                                expected_revision=getattr(self, "_expected_revision", 0),
                                                observation_seq=self._observation_seq,
                                            )
                                        )
                                        emit_diag_log(
                                            logger,
                                            "move_conflict",
                                            self._diag_ring,
                                            conflict_id=self._active_conflict_id,
                                            candidates=conflict_cands,
                                        )
                                        self._maybe_schedule_debug_dump(
                                            "move_conflict",
                                            conflict_id=self._active_conflict_id,
                                            candidates=conflict_cands,
                                        )
                                else:
                                    self._active_conflict_candidates = ()
                                    self._active_conflict_id = None
                            else:
                                self._active_conflict_candidates = ()
                                self._active_conflict_id = None
                        if tr:
                            tr_pending = (
                                self._move_detector.leader_for(active_expected_color)
                                if is_real_md
                                else self._move_detector.pending_move
                            )
                            peak = "-" if pending_peak is None else f"{pending_peak:.2f}"
                            tr.note(
                                f"pend={tr_pending} seen={candidate_sightings + 1}/"
                                f"{selected_required_frames} peak={peak} confirmed={move_result}"
                            )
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
                                    witness_ok, witness_conf, _ = self._witness_cell_unaveraged_detections(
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
                                    conf = color_conf_map.get(
                                        (row, col, color),
                                        self._prev_color_conf_map.get((row, col, color), 0.0),
                                    )
                                else:
                                    is_spilled = False
                                    conf = conf_map.get((row, col), self._prev_conf_map.get((row, col), 0.0))
                                conf = (
                                    self._conf_peak.gate_confidence(row, col, conf, color=color)
                                    if is_real_peak
                                    else self._conf_peak.gate_confidence(row, col, conf)
                                )
                                # A cell with a track record of lying must clear a
                                # higher bar before it may auto-play; it can still
                                # reach the user via the confirmation card.
                                ambiguous_gate = self._ambiguous_confidence
                                if self._move_detector.is_suspect(row, col):
                                    ambiguous_gate = min(0.95, ambiguous_gate + SUSPECT_CONFIDENCE_BONUS)
                                ambig_reason = None
                                if is_spilled:
                                    ambig_reason = "spilled"
                                elif self._ref_disputed[row, col]:
                                    ambig_reason = "ref_disputed"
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
                                        self._queue_move_event(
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
                                            self._diag_ring,
                                            row=row,
                                            col=col,
                                            color=color,
                                            reason=ambig_reason,
                                        )
                                        self._maybe_schedule_debug_dump(
                                            "ambiguous_stone",
                                            row=row,
                                            col=col,
                                            color=color,
                                            reason=ambig_reason,
                                        )
                                else:
                                    witness_ok = True
                                    raw_witness_detections = None
                                    should_witness = (
                                        raw_warped is not None
                                        and isinstance(self._averager, FrameAverager)
                                        and self._averager.n > 1
                                        and len(self._averager._frames) > 1
                                    )
                                    if should_witness:
                                        witness_ok, witness_conf, raw_witness_detections = (
                                            self._witness_cell_unaveraged_detections(
                                                raw_warped, row, col, color, min_conf=self._add_threshold
                                            )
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
                                            expected_node_id=self._expected_node_id,
                                            camera_stream_generation=self._last_camera_stream_generation,
                                            camera_frame_seq=self._last_camera_frame_seq,
                                            conflict_id=prior_conflict_id,
                                        )
                                        if local_window is not None:
                                            self._stage_reference_candidate(
                                                confirmed,
                                                denied_stable,
                                                denied_observation,
                                                ref_gray,
                                                raw_detections=(
                                                    raw_witness_detections if should_witness else current_raw_detections
                                                ),
                                            )
                                            if local_window.candidate is None:
                                                local_window.candidate = confirmed
                                        else:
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
                                                self._stage_reference_candidate(
                                                    confirmed,
                                                    denied_stable,
                                                    denied_observation,
                                                    ref_gray,
                                                    raw_detections=(
                                                        raw_witness_detections
                                                        if should_witness
                                                        else current_raw_detections
                                                    ),
                                                )
                                                self._publish_status(
                                                    observed_board
                                                    if (self._frame_usable or self._frame_unusable_reason == "paused")
                                                    else None
                                                )
                                                self._emit_event(confirmed)
                                                self._move_detector.force_sync(observed_board)
                                                claimed_this_frame = (row, col, color)
                                                emit_diag_log(
                                                    logger,
                                                    "move_confirmed",
                                                    self._diag_ring,
                                                    row=row,
                                                    col=col,
                                                    color=color,
                                                    observation_seq=self._observation_seq,
                                                )
                                                self._maybe_schedule_debug_dump(
                                                    "move_confirmed",
                                                    row=row,
                                                    col=col,
                                                    color=color,
                                                    observation_seq=self._observation_seq,
                                                )
                        else:
                            pending_after = (
                                self._move_detector.leader_for(active_expected_color)
                                if is_real_md
                                else self._move_detector.pending_move
                            )
                            if pending_after is not None and pending_after != pending_before:
                                r, c, clr = pending_after
                                # "确认中" chip (PRD §3.2/Q3): first frame of the 3-frame window
                                self._queue_move_event(
                                    {
                                        "type": "move_pending",
                                        "data": {"row": int(r), "col": int(c), "color": int(clr)},
                                    }
                                )
                        self._prev_conf_map = conf_map
                        self._prev_color_conf_map = color_conf_map
                        active_pending_after = (
                            self._move_detector.leader_for(active_expected_color)
                            if is_real_md
                            else self._move_detector.pending_move
                        )
                        md_in_conflict = bool(self._move_detector.in_conflict) if is_real_md else False

                        about_to_confirm = (
                            self._move_detector.about_to_confirm_for(active_expected_color)
                            if is_real_md
                            else self._move_detector.about_to_confirm
                        )
                        if move_result is None and not about_to_confirm:
                            self._promote_stuck_stone(
                                detections,
                                w,
                                h,
                                observed_board,
                                masked,
                                expected_color=active_expected_color,
                                _use_active=False,
                            )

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
                            emit_diag_log(logger, evt.type.value, self._diag_ring, data=evt.data)
                            self._maybe_schedule_debug_dump(evt.type.value, data=evt.data)
                        self._emit_event(
                            {
                                "type": evt.type.value,
                                "data": evt.data,
                                "binding_epoch": getattr(self, "_binding_epoch", 0),
                                "expected_revision": getattr(self, "_expected_revision", 0),
                            }
                        )

                    if local_window is not None:
                        candidate = local_window.candidate
                        if (
                            candidate is not None
                            and int(observed_board[candidate.row, candidate.col]) != candidate.color
                        ):
                            local_window.candidate = None
                        local_pending = (
                            self._move_detector.leader_for(active_expected_color)
                            if isinstance(self._move_detector, MoveDetector)
                            else self._move_detector.pending_move
                        )
                        self._emit_event(
                            LocalWindowObservation(
                                token=local_window.token,
                                board=observed_board.tolist(),
                                observation_seq=self._observation_seq,
                                camera_seq=int(camera_seq),
                                camera_ts=float(camera_ts),
                                candidate=local_window.candidate,
                                pending=bool(
                                    local_pending is not None
                                    or local_window.ambiguous_points
                                    or self._promoter._streaks
                                ),
                                ambiguous_points=[list(cell) for cell in sorted(local_window.ambiguous_points)],
                                session_id=self._local_confirmation_session_id,
                                exposure=local_exposure,
                            )
                        )

                    if tr:
                        tr.mark("move")
                    self._maybe_send_preview(warped, all_detections)
                    if tr:
                        tr.mark("preview")

                else:
                    if self._local_window is not None:
                        self._local_window.reset_lighting()
                    self._frame_usable = False
                    self._frame_unusable_reason = "board_lost"
                    self._last_published_board = None

            elif frame is None:
                # Camera dropout has no motion-frame decision to reset the average for us.
                self._averager.reset()
                self._frame_usable = False
                self._frame_unusable_reason = "usb_recovery" if self._usb_waiting_fresh else "camera_dropout"
                self._last_published_board = None
                self._consecutive_none_frames += 1
            else:
                self._frame_usable = False
                prev_reason = getattr(self, "_frame_unusable_reason", "")
                sync_state_val = self._sync.state.value
                if prev_reason in _STICKY_FAILURE_REASONS:
                    self._frame_unusable_reason = prev_reason
                    self._last_published_board = None
                elif sync_state_val in ("board_lost", "degraded"):
                    self._frame_unusable_reason = sync_state_val
                    self._last_published_board = None
                elif self._paused:
                    self._frame_unusable_reason = "paused"
                else:
                    self._frame_unusable_reason = "motion"

            if (
                not board_detected
                and not self._local_confirmation_mode
                and not self._hint_gate.holds_moves
                and should_feed_sync_frame(frame is not None, motion_stable)
                and (frame is not None or self._consecutive_none_frames >= 3)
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
                        self._record_dump_frame(
                            observation_seq=self._observation_seq,
                            frame_seq=camera_seq,
                            exposure_ok=False,
                            motion_still=motion_stable,
                            board_detected=False,
                            delta_count=0,
                            pending_move=None,
                            raw_frame=frame,
                        )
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
                            emit_diag_log(logger, evt.type.value, self._diag_ring, data=evt.data)
                            self._maybe_schedule_debug_dump(evt.type.value, data=evt.data)
                        self._emit_event(
                            {
                                "type": evt.type.value,
                                "data": evt.data,
                                "binding_epoch": getattr(self, "_binding_epoch", 0),
                                "expected_revision": getattr(self, "_expected_revision", 0),
                            }
                        )

            self._publish_status(
                observed_board if (self._frame_usable or self._frame_unusable_reason == "paused") else None
            )
            if frame is not None:
                self._last_raw = frame
            if tr:
                tr.mark("sync")
                tr.emit()

            elapsed = time.monotonic() - loop_start
            sleep_time = target_interval - elapsed
            if sleep_time > 0:
                time.sleep(sleep_time)

        if self._owns_camera:
            self._camera.close()

    def _setup_active(self) -> bool:
        return bool(
            self._sync.state == SyncState.SETUP_IN_PROGRESS
            or isinstance(getattr(self._sync, "_target_board", None), np.ndarray)
        )

    def needs_frames(self) -> bool:
        """有人要看棋盘才处理画面:实体对局绑定、做题/摆谱监视、摆棋准备、有人开着识别预览。"""
        return bool(
            self._usb_waiting_fresh
            or (self._bound and not self._game_over)
            or self._monitor
            or self._viewer_active
            or self._setup_active()
        )

    def _publish_status(self, observed_board) -> None:
        # `self._camera` is duck-typed across two incompatible shapes here:
        #   - CameraManager (vision/camera.py:184-188): `is_connected` is a @property
        #     returning a plain bool. This is what we get whenever no camera is
        #     injected (camera=None -> worker_inprocess.py:161), e.g. desktop runs and
        #     every test that doesn't inject a fake.
        #   - CameraHub (web/core/camera_hub.py:63): `is_connected` is a METHOD. This
        #     is what service.py:45 injects for the physical-board path.
        # Reading `self._camera.is_connected` unconditionally as an attribute is always
        # truthy against CameraHub (a bound method object); calling it unconditionally
        # raises TypeError against CameraManager (`bool` is not callable). CameraHub
        # itself already handles reading ITS inner camera this way
        # (camera_hub.py:64, `getattr(self._camera, "is_connected", False)` — treated
        # as a property, never called) — mirror that tolerance here.
        c = self._camera.is_connected
        camera_connected = bool(c() if callable(c) else c)
        local_ready = bool(
            self._local_confirmation_mode
            and self._bound
            and self._local_confirmation_session_id is not None
            and self._local_bootstrap_state == "ready"
            and self._reference is not None
            and camera_connected
            and self._geometry is not None
            and not self._usb_requested.is_set()
            and not self._usb_waiting_fresh
        )
        if self._local_confirmation_mode:
            # Bootstrap validates the real reference against the current game. Local idle
            # deliberately never feeds _sync.update, so finish its pose transition here.
            if self._local_bootstrap_state != "bootstrap":
                self._local_exposure_rebootstrap = False
            if local_ready:
                self._sync.confirm_pose_lock()
            elif not (self._local_exposure_rebootstrap and self._local_bootstrap_state == "bootstrap"):
                self._sync.bind()
        current = (
            self._reference_target is not None
            and self._reference_position == self._reference_target
            and self._reference is not None
            and self._reference_origin is not None
            and self._reference_live()
            and not self._ref_disputed.any()
            and self._reference_reason is None
        )
        if current:
            reference_status = "current"
        elif self._reference_target is None or self._ref_mode == "off":
            reference_status = "unavailable"
        elif (
            self._ref_disputed.any()
            or self._reference_reason
            in ("refresh witness mismatch", "refresh owner gate rejected", "refresh preparation failed")
            or (self._reference_attempt is not None and self._reference_attempt.spent >= 2)
        ):
            reference_status = "limited"
        elif time.monotonic() - self._reference_pending_at < 5:
            reference_status = "pending"
        else:
            reference_status = "limited"
        reason = str(getattr(self, "_frame_unusable_reason", "") or "")
        if observed_board is not None:
            detected_board = observed_board.tolist()
        elif reason == "motion" and getattr(self, "_last_published_board", None) is not None:
            detected_board = self._last_published_board.tolist()
        else:
            detected_board = None
        self._status = WorkerStatus(
            reference_status=reference_status,
            reference_reason=None if current else self._reference_reason,
            reference_target_node_id=self._reference_target.expected_node_id if self._reference_target else None,
            reference_target_revision=self._reference_target.expected_revision if self._reference_target else None,
            reference_source_node_id=self._reference_position.expected_node_id if self._reference_position else None,
            reference_source_revision=self._reference_position.expected_revision if self._reference_position else None,
            camera_status="connected" if camera_connected else "disconnected",
            pose_lock_status=(
                "locked" if self._sync.state not in (SyncState.UNBOUND, SyncState.CALIBRATING) else "unlocked"
            ),
            sync_state=self._sync.state.value,
            detected_board=detected_board,
            last_motion_at=self._last_motion_at,
            hint_lighting=self._hint_gate.status_with_motion(self._last_motion_at),
            camera_ready=bool(camera_connected),
            geometry_ready=self._geometry is not None or not self._require_geometry,
            model_ready=True,
            recognition_ready=bool(
                camera_connected
                and (self._geometry is not None or not self._require_geometry)
                and not self._usb_requested.is_set()
                and not self._usb_waiting_fresh
            ),
            observation_seq=self._observation_seq,
            frame_demand=self.needs_frames(),
            local_confirmation_mode=self._local_confirmation_mode,
            local_confirmation_session_id=self._local_confirmation_session_id,
            local_confirmation_game_id=self._local_confirmation_game_id,
            local_confirmation_mode_generation=self._local_mode_generation,
            local_confirmation_ready=local_ready,
            local_confirmation_bootstrap_state=self._local_bootstrap_state,
            camera_stream_generation=self._last_camera_stream_generation,
            camera_frame_seq=self._last_camera_frame_seq,
            camera_frame_ts=self._last_camera_frame_ts,
            frame_usable=bool(getattr(self, "_frame_usable", False)),
            frame_unusable_reason=reason,
            expected_node_id=self._expected_node_id,
            conflict_id=self._active_conflict_id,
            conflict_candidates=[[int(r), int(c), int(clr)] for r, c, clr in self._active_conflict_candidates],
        )

    def _drain_commands(self) -> None:
        while True:
            try:
                cmd: WorkerCommand = self._cmd_queue.get_nowait()
            except queue.Empty:
                break

            if cmd.action == CommandType.SHUTDOWN:
                self._running = False
            elif cmd.action == CommandType.RELEASE_CONFIRMED_MOVE:
                token = tuple(cmd.data["token"])
                self._sync.release_confirmed_move(token)
                if self._reference_candidate is not None and self._reference_candidate.token == token:
                    self._reference_candidate = None
            elif cmd.action == CommandType.ACCEPT_REFERENCE_CANDIDATE:
                self._accept_reference_candidate(cmd.data)
            elif cmd.action == CommandType.BIND:
                self._reference_candidate_enabled = cmd.data.get("reference_candidate_enabled") is True
                same_source = (
                    cmd.data.get("source_nonce") is not None
                    and cmd.data.get("source_nonce") == self._reference_source_nonce
                    and cmd.data.get("worker_generation") == self._reference_worker_generation
                )
                carry_pair = []
                if same_source and self._reference_pair:
                    context, _, _, metadata = self._reference_pair[-1]
                    if (
                        context[0] == id(self._geometry)
                        and self._camera_current(metadata)
                        and (self._lighting_disabled or context[-1] == self._lighting_snapshot())
                    ):
                        carry_pair = self._reference_pair.copy()
                preserve = (
                    same_source
                    and cmd.data.get("preserve_reference") is True
                    and self._reference_live()
                    and self._commit_reference_origin(self._reference_origin, lambda: None)
                )
                self._reference_preserved_reason = self._reference_reason if preserve else None
                self._reference_rebind_attempt = same_source and self._reference_attempt is not None
                if not same_source:
                    self._reference_attempt = None
                self._reference_source_nonce = cmd.data.get("source_nonce")
                self._reference_worker_generation = cmd.data.get("worker_generation")
                self._reference_target = None
                self._reference_candidate = None
                self._candidate_attempted_token = None
                self._clear_reference_source()
                self._binding_epoch = int(cmd.data.get("binding_epoch", 0))
                self._expected_revision = 0
                self._authority_versioned = bool(cmd.data.get("authority_versioned", True))
                self._expected_node_id = None
                self._expected_color = None
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._sync.invalidate_confirmed_move()
                self._local_exposure_rebootstrap = False
                self._game_over = False
                self._bound = True
                self._paused = False  # defensive reset against a previous session's leftover pause
                self._frame_usable = False
                self._frame_unusable_reason = ""
                self._last_published_board = None
                self._sync.bind()
                if not preserve:
                    self._invalidate_reference("bind")
                self._reference_pair = carry_pair  # bounded owner facts only; never retain BGR across bind
                self._reference_reason = "awaiting target after bind"
                self._drop_denials("bind")
            elif cmd.action == CommandType.UNBIND:
                self._reference_candidate_enabled = False
                self._reference_target = None
                self._reference_attempt = None
                self._reference_source_nonce = None
                self._reference_worker_generation = None
                self._binding_epoch = 0
                self._expected_revision = 0
                self._authority_versioned = True
                self._expected_node_id = None
                self._expected_color = None
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._local_confirmation_mode = False
                self._local_confirmation_session_id = None
                self._local_confirmation_game_id = None
                self._local_window = None
                self._local_bootstrap_state = "idle"
                self._local_exposure_rebootstrap = False
                self._game_over = False
                self._bound = False
                self._sync = SyncStateMachine()
                self._motion_filter.reset()
                self._prev_observed_board = None  # drop voting state across sessions
                self._last_stable_board = None
                self._frame_usable = False
                self._frame_unusable_reason = ""
                self._last_published_board = None
                self._clear_conf_maps()
                self._ambig_last_emit = {}
                self._averager.reset()
                self._promoter.reset()
                self._move_detector.reset_suspicion()  # a new session starts every cell at zero
                self._last_raw = None
                self._last_bstats = None
                self._glow_pending.clear()
                self._invalidate_reference("unbind")
                self._ref_disputed[:] = False
                self._ref_evidence[:] = 0
                self._reference_conflict_attempted.clear()
                self._drop_denials("unbind")
                self._release_runtime_exposure_if_idle()
            elif cmd.action == CommandType.SEED_RUNTIME_EXPOSURE:
                if self._runtime_exposure is not None:
                    exp = cmd.data.get("exposure")
                    if exp is not None:
                        self._runtime_exposure.seed_suppressed(float(exp))
                        self._runtime_exposure.clear_streaks()
                        self._exposure_pending_gen = None
                        self._exposure_settle_frames = UVC_SETTLE_FRAMES
                        self._pending_ambient_emit = True
                        self._last_bstats = None
            elif cmd.action == CommandType.CONFIRM_POSE_LOCK:
                self._sync.invalidate_confirmed_move()
                self._sync.confirm_pose_lock()
            elif cmd.action == CommandType.SET_LOCAL_CONFIRMATION_MODE:
                enabled = bool(cmd.data.get("enabled", False))
                session_id = cmd.data.get("session_id")
                game_id = cmd.data.get("game_id")
                generation = int(cmd.data.get("mode_generation", self._local_mode_generation + 1))
                if generation < self._local_mode_generation:
                    continue
                self._local_mode_generation = generation
                self._reference_candidate_enabled = cmd.data.get("reference_candidate_enabled") is True
                nonce = cmd.data.get("source_nonce")
                worker_generation = cmd.data.get("worker_generation")
                if nonce is not None and (nonce, worker_generation) != (
                    self._reference_source_nonce,
                    self._reference_worker_generation,
                ):
                    self._invalidate_reference("local source changed")
                    self._reference_target = None
                    self._reference_attempt = None
                    self._reference_source_nonce = nonce
                    self._reference_worker_generation = worker_generation
                if (enabled, session_id, game_id) == (
                    self._local_confirmation_mode,
                    self._local_confirmation_session_id,
                    self._local_confirmation_game_id,
                ):
                    last_board = getattr(self, "_last_published_board", None)
                    if self._frame_usable and last_board is None:
                        self._frame_usable = False
                    self._publish_status(last_board if self._frame_usable else None)
                    continue
                if enabled and (session_id, game_id) != (
                    self._local_confirmation_session_id,
                    self._local_confirmation_game_id,
                ):
                    self._invalidate_reference("local game changed")
                    self._drop_denials("local game changed")
                self._sync.invalidate_confirmed_move()
                self._local_confirmation_mode = enabled
                self._local_confirmation_session_id = session_id
                self._local_confirmation_game_id = game_id
                self._local_window = None
                self._local_exposure_rebootstrap = False
                self._reset_local_accumulators()
                self._frame_usable = False
                self._frame_unusable_reason = ""
                if not enabled:
                    self._local_bootstrap_state = "idle"
                elif not self.supports_local_confirmation:
                    self._local_bootstrap_state = "unavailable"
                elif self._reference is not None:
                    self._local_bootstrap_state = "ready"
                else:
                    self._local_bootstrap_started = time.monotonic()
                    self._local_bootstrap_deadline = self._local_bootstrap_started + LOCAL_BOOTSTRAP_SECONDS
                    self._local_bootstrap_state = "bootstrap"
                    if self._expected_np is not None:
                        self._move_detector.force_sync(self._expected_np)
                self._publish_status(None)
            elif cmd.action == CommandType.OPEN_LOCAL_WINDOW:
                if not (
                    self._local_confirmation_mode
                    and self._bound
                    and self._local_bootstrap_state == "ready"
                    and self._reference is not None
                    and self._geometry is not None
                    and callable(getattr(self._camera, "read_frame_identified", None))
                    and cmd.data["deadline_monotonic"] > time.monotonic()
                ):
                    continue
                expected = np.array(cmd.data["expected_board"], dtype=int)
                window_expected_color = int(cmd.data["expected_color"])
                window_expected_node_id = cmd.data.get("expected_node_id")
                self._expected_np = expected
                self._expected_node_id = window_expected_node_id
                self._expected_color = window_expected_color
                self._sync.set_expected_board(expected, expected_node_id=window_expected_node_id)
                self._move_detector.force_sync(expected)
                self._reset_local_accumulators()
                self._local_window = _LocalWindow(
                    token=cmd.data["token"],
                    opened_monotonic=cmd.data["opened_monotonic"],
                    deadline_monotonic=cmd.data["deadline_monotonic"],
                    expected_node_id=window_expected_node_id,
                    expected_color=window_expected_color,
                    geometry=self._geometry,
                    last_camera_seq=self._local_last_camera_seq,
                    last_camera_ts=cmd.data["opened_monotonic"],
                )
            elif cmd.action == CommandType.CANCEL_LOCAL_WINDOW:
                if self._local_window is not None and self._local_window.token == cmd.data["token"]:
                    self._local_window = None
                    if self._expected_np is not None:
                        self._move_detector.force_sync(self._expected_np)
            elif cmd.action == CommandType.COMPLETE_LOCAL_WINDOW:
                window = self._local_window
                if window is None or window.token != cmd.data["token"]:
                    continue
                accepted = np.array(cmd.data["accepted_board"], dtype=int)
                target = cmd.data.get("accepted_target")
                if (
                    target is None
                    or target != self._reference_target
                    or cmd.data.get("source_nonce") != self._reference_source_nonce
                    or cmd.data.get("worker_generation") != self._reference_worker_generation
                    or hashlib.sha256(np.asarray(accepted, dtype=np.int8, order="C").tobytes()).hexdigest()
                    != target.board_digest
                ):
                    self._reference_candidate = None
                    self._local_window = None
                    continue
                self._expected_np = accepted
                self._sync.set_expected_board(accepted, expected_node_id=cmd.data.get("expected_node_id"))
                self._move_detector.force_sync(accepted)
                # Reuse the final qualified raw frame, never the reference-corrected board.
                # The original guards still demand raw agreement, no lamps and no veto.
                target = cmd.data.get("accepted_target")
                candidate = self._reference_candidate
                if (
                    target is not None
                    and target == self._reference_target
                    and candidate is not None
                    and window.candidate is not None
                    and candidate.token == window.candidate.token
                    and window.geometry is self._geometry
                    and not window.lit
                    and not window.vetoing
                ):
                    self._accept_reference_candidate(
                        {
                            "accepted_target": target,
                            "move_token": candidate.token,
                            "baseline_target": candidate.baseline,
                            "accepted_parent_node_id": candidate.baseline.expected_node_id,
                            "accepted_board": accepted,
                        }
                    )
                self._reference_candidate = None
                self._local_window = None
            elif cmd.action == CommandType.SET_EXPECTED_BOARD:
                epoch = int(cmd.data.get("binding_epoch", 0))
                revision = int(cmd.data.get("expected_revision", 0))
                if epoch and epoch != getattr(self, "_binding_epoch", 0):
                    continue
                if revision and revision < getattr(self, "_expected_revision", 0):
                    continue
                board = np.array(cmd.data["board"], dtype=int)
                nonce = cmd.data.get("source_nonce")
                generation = cmd.data.get("worker_generation")
                if nonce is not None and (
                    nonce != self._reference_source_nonce or generation != self._reference_worker_generation
                ):
                    continue
                target = None
                digest = hashlib.sha256(np.asarray(board, dtype=np.int8, order="C").tobytes()).hexdigest()
                if nonce is not None and generation is not None and revision and epoch:
                    if cmd.data.get("board_digest", digest) != digest:
                        continue
                    target = ReferenceTargetKey(
                        nonce, generation, epoch, revision, cmd.data.get("expected_node_id"), digest
                    )
                if revision and revision != getattr(self, "_expected_revision", 0):
                    self._sync.invalidate_confirmed_move()
                previous = self._reference_target
                attempt = self._reference_attempt
                recovery = cmd.data.get("recovery_id")
                same_position = (
                    attempt is not None
                    and target is not None
                    and (
                        attempt.target.source_nonce,
                        attempt.target.worker_generation,
                        attempt.target.expected_node_id,
                        attempt.target.board_digest,
                    )
                    == (target.source_nonce, target.worker_generation, target.expected_node_id, target.board_digest)
                )
                remap = self._reference_rebind_attempt and same_position
                new_recovery = recovery is not None and (attempt is None or recovery != attempt.recovery_id)
                if target != previous or new_recovery:
                    if remap and not new_recovery:
                        attempt.target = target
                    elif target is not None:
                        self._reference_attempt = _ReferenceAttempt(target, recovery)
                    else:
                        self._reference_attempt = None
                    if (
                        remap
                        and self._reference_position is not None
                        and self._reference_position.expected_node_id == target.expected_node_id
                        and self._reference_position.board_digest == target.board_digest
                        and self._reference_live()
                    ):
                        self._commit_reference_origin(
                            self._reference_origin, lambda: setattr(self, "_reference_position", target)
                        )
                    self._reference_pending_at = time.monotonic()
                    self._reference_reason = (
                        getattr(self, "_reference_preserved_reason", None)
                        if remap and self._reference_position == target
                        else "awaiting qualified target photo"
                    )
                prev_revision = getattr(self, "_expected_revision", 0)
                prev_node_id = getattr(self, "_expected_node_id", None)
                prev_expected_color = getattr(self, "_expected_color", None)
                new_node_id = cmd.data.get("expected_node_id")
                expected_player = cmd.data.get("expected_player")
                self._reference_rebind_attempt = False
                self._reference_target = target
                self._expected_revision = revision
                self._expected_node_id = new_node_id
                self._expected_color = BLACK if expected_player == "B" else WHITE if expected_player == "W" else None
                unchanged = self._expected_np is not None and np.array_equal(board, self._expected_np)
                if self._reference is not None and not np.array_equal(board, self._reference.board):
                    # Undo, sibling navigation and captures can move the game away from the
                    # reference position. Mark it stale, but keep its image until a clean frame
                    # replaces it: unchanged pixels still give valid evidence for each cell.
                    # Repeated expected-board updates from the orchestrator must keep it too.
                    ref_board = self._reference.board
                    kept = bool(np.all((ref_board == EMPTY) | (board == ref_board)))
                    added = int(((ref_board == EMPTY) & (board != EMPTY)).sum())
                    # Keep the old image until a clean replacement is captured. This also covers
                    # monitor-driven 摆谱, which may guide several moves without a dark frame.
                    if not kept or added > 1:
                        self._ref_stale = True
                for cell in [c for c in self._denied if board[c[0]][c[1]] != EMPTY]:
                    del self._denied[cell]
                    logger.info("not-a-stone (%d,%d) released: the game record now has a stone there", *cell)
                self._pending_denials.difference_update(
                    {c for c in self._pending_denials if board[c[0]][c[1]] != EMPTY}
                )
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
                # else: analysis-stream repeat (game_updates arrive every ~0.25s while the
                # engine streams) with a clean baseline. force_syncing on every repeat reset
                # the confirmation counter faster than it could ever reach
                # move_confirm_frames — the "first move never registers" killer. A repeat
                # with a POLLUTED baseline (prev_board != expected: a confirmed move was
                # rejected downstream) still force_syncs — that is the poller's re-arm.
            elif cmd.action == CommandType.RESAMPLE_CONFLICT:
                self._averager.reset()
                self._prev_observed_board = None
                self._last_published_board = None
                self._clear_conf_maps()
                self._move_detector.clear_candidates()
                self._conf_peak.observe(None, {})
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
            elif cmd.action == CommandType.ENTER_SETUP_MODE:
                target = np.array(cmd.data["target_board"], dtype=int)
                self._expected_node_id = None
                self._expected_color = None
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._sync.enter_setup_mode(target, setup_id=cmd.data.get("setup_id"))
                self._invalidate_reference("setup mode")
                if self._monitor and not self._game_active:
                    # A clean setup frame is the monitor's reference before the next guidance lamp lights.
                    self._expected_np = target
            elif cmd.action == CommandType.RESET_SYNC:
                self._sync.invalidate_confirmed_move()
                self._invalidate_reference("resync")
                self._candidate_attempted_token = None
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
                # Parity with worker.py RESET_SYNC (the SBC path): do NOT null the observed /
                # stable boards here. Keeping them means a leftover on a captured point stays
                # visible so the LED planner keeps its "remove" lamp burning (removal guidance
                # survives recovery); the durable `masked` skip in detect_new_move — not a
                # transient baseline — is what stops it re-injecting as a move (review wzceinjdc).
                self._clear_conf_maps()
                self._conf_peak.observe(None, {})
                self._clear_conflict_state()
                self._clear_suppressed_pending_illegal()
                self._ambig_last_emit = {}
                self._averager.reset()
                self._promoter.reset()  # declined ambiguous prompt resets sync — don't re-fire
                self._frame_usable = False
                self._frame_unusable_reason = ""
                self._last_published_board = None
            elif cmd.action == CommandType.DENY_STONE:
                self._deny_stone(int(cmd.data["row"]), int(cmd.data["col"]))
            elif cmd.action == CommandType.SET_VIEWER_ACTIVE:
                self._viewer_active = cmd.data.get("active", False)
            elif cmd.action == CommandType.SET_GEOMETRY:
                self._sync.invalidate_confirmed_move()
                self.set_geometry(cmd.data.get("geometry"))
                self._averager.reset()  # warp content changes with the new lock
            elif cmd.action == CommandType.SET_MONITOR:
                active = cmd.data.get("active", False)
                if active != self._monitor:
                    self._sync.invalidate_confirmed_move()
                self._monitor = active
                if not self._monitor and not self._game_active:
                    self._sync = SyncStateMachine()  # Reset (mirror UNBIND)
                    self._move_armed = False
                    self._expected_np = None
                    self._expected_node_id = None
                    self._expected_color = None
                    self._frame_usable = False
                    self._frame_unusable_reason = ""
                    self._last_published_board = None
                    self._clear_conflict_state()
                    self._clear_suppressed_pending_illegal()
                    self._invalidate_reference("monitor stopped")
                    self._ref_disputed[:] = False
                    self._ref_evidence[:] = 0
                    self._reference_conflict_attempted.clear()
                if not self._monitor:
                    self._release_runtime_exposure_if_idle()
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
                    self._last_published_board = None
                    self._clear_conf_maps()
                    self._conf_peak.observe(None, {})
                    self._clear_conflict_state()
                    self._clear_suppressed_pending_illegal()
                    self._ambig_last_emit = {}
                    self._averager.reset()
                    self._promoter.reset()
                    self._local_window = None
                    self._reference_candidate = None
                    self._release_runtime_exposure_if_idle()
            elif cmd.action == CommandType.PAUSE_DETECTION:
                self._paused = True
            elif cmd.action == CommandType.RESUME_DETECTION:
                self._paused = False
            elif cmd.action == CommandType.BEGIN_HINT_LIGHTING:
                if (
                    self._game_active
                    and not self._paused
                    and not self._local_confirmation_mode
                    and self._expected_np is not None
                    and not self._sync.has_confirmed_move
                    and (
                        self._move_detector.leader_for(self._active_expected_color()) is None
                        if isinstance(self._move_detector, MoveDetector)
                        else self._move_detector.pending_move is None
                    )
                    and cmd.data["binding_epoch"] == self._binding_epoch
                ):
                    self._hint_gate.begin(
                        cmd.data["token"], {tuple(p) for p in cmd.data["points"]}, started_at=cmd.data["started_at"]
                    )
                    self._hint_dark_frame = self._last_raw
                    self._update_lit_points(measure=False)
            elif cmd.action == CommandType.HINT_LIGHTING_SHOWN:
                if cmd.data["token"] == self._hint_gate.token:
                    self._hint_glow_shown_at = cmd.data["shown_at"]
                    self._schedule_glow(self._hint_gate.cells, self._hint_dark_frame)
            elif cmd.action == CommandType.FINISH_HINT_LIGHTING:
                if self._hint_gate.finish(cmd.data["token"], shown_at=cmd.data["shown_at"], dark=cmd.data["dark"]):
                    self._hint_dark_frame = self._hint_glow_shown_at = None
                    self._glow_pending -= self._hint_gate.cells
                    self._update_lit_points()
                    self._reset_local_accumulators(reset_motion=False)
                    self._frame_usable = False
                    self._frame_unusable_reason = ""
                    if self._expected_np is not None:
                        self._move_detector.force_sync(self._expected_np)
            elif cmd.action == CommandType.SET_LIT_POINTS:
                self._ordinary_lighting = (
                    {tuple(p) for p in cmd.data.get("points", [])},
                    {tuple(p) for p in cmd.data.get("mask_points", cmd.data.get("points", []))},
                )
                self._update_lit_points()

    def _update_lit_points(self, *, measure: bool = True) -> None:
        ordinary, mask = self._ordinary_lighting
        lit = ordinary | self._hint_gate.cells
        for cell in self._lit_points - lit:
            self._denial_unlit_wait[cell] = GLOW_SETTLE_FRAMES
        self._masked_lit_points = mask | self._hint_gate.cells
        self._glow_pending &= lit
        # Separate blinking removal lamps (subset mask < ordinary) from steady guidance placements
        # so removal toggles never cancel or poison the pre-lamp reference for steady cells.
        blinking = (mask & ordinary) if (mask and mask < ordinary) else set()
        added = (lit - self._lit_points) - blinking
        if measure and added:
            if not self._glow_pending:
                self._schedule_glow(added, self._last_raw)
        elif not lit:
            self._glow_ref = None
        self._lit_points = lit

    def _schedule_glow(self, cells: set[tuple[int, int]], dark_frame) -> None:
        if dark_frame is None:
            self._glow_pending = set()
            self._glow_ref = None
            return
        self._glow_ref = dark_frame
        self._glow_pending = cells.copy()
        self._glow_lit_at = time.monotonic()
        self._glow_wait = GLOW_SETTLE_FRAMES

    def _maybe_send_preview(self, warped: np.ndarray, detections: list | None = None) -> None:
        if not self._viewer_active:
            return
        now = time.monotonic()
        if now - self._last_preview_time < 1.0 / PREVIEW_FPS:
            return
        h, w = warped.shape[:2]
        preview = cv2.resize(warped, (PREVIEW_SIZE, PREVIEW_SIZE), interpolation=cv2.INTER_LINEAR)
        sx, sy = PREVIEW_SIZE / w, PREVIEW_SIZE / h
        # Debug overlay draws exactly what the pipeline ingests: the keep-threshold,
        # deduplicated detections. Green box = would ADD a new stone (>= add threshold);
        # red = keep-only (sustains an existing stone, can never add one). Re-detecting
        # at a lower threshold here previously drew boxes the pipeline never saw —
        # pure confusion, plus a wasted inference per preview frame.
        thr = self._add_threshold
        overlay_dets = detections or []
        label = {0: "B", 1: "W", 2: "R", 3: "G"}
        for d in overlay_dets:
            x1, y1, x2, y2 = d.bbox
            p1, p2 = (int(x1 * sx), int(y1 * sy)), (int(x2 * sx), int(y2 * sy))
            color = (0, 200, 0) if d.confidence >= thr else (0, 0, 235)  # BGR: green accepted, red rejected
            cv2.rectangle(preview, p1, p2, color, 2)
            cv2.putText(
                preview,
                f"{label.get(d.class_id, '?')}{d.confidence:.2f}",
                (p1[0], max(p1[1] - 4, 14)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.55,
                color,
                1,
                cv2.LINE_AA,
            )
        _, jpeg = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
        with self._preview_lock:
            self._preview_jpeg = jpeg.tobytes()
        self._last_preview_time = now
