"""Frame-feeding / move-detection gates + move-event routing, shared by both vision workers.

bound      = game-session BIND (对弈路径，行为保持不变)
monitor    = tsumego/physical monitor mode (无 session)
paused     = 提示白灯/试下期间挂起一切识别
move_armed = 前端相位显式 arm（仅"轮到用户落子"时 true——SYNCED 只是必要条件，
             清盘/摆放/应手完成后都会短暂 SYNCED，不能据此推断轮到用户）

Routing contract (LOCKED BY TESTS): bound moves -> ConfirmedMove dataclass consumed by
the game poller; monitor moves -> dict event fanned out over /ws/vision (Task 5 pump).
"""

from __future__ import annotations

import math
from collections.abc import Set as AbstractSet
from typing import Any, Sequence

import numpy as np

from katrain.vision.board_state import EMPTY
from katrain.vision.ipc import ConfirmedMove
from katrain.vision.sync import candidate_capture_exempt_cells


class HintObservationGate:
    """Allow masked observations while a lamp is on, then confirm only from fresh frames."""

    def __init__(self):
        self.token: str | None = None
        self.cells: set[tuple[int, int]] = set()
        self.started_at = 0.0
        self._stone_seen = False
        self._after: float | None = None
        self._last_camera_seq = 0

    @property
    def status(self) -> tuple[str | None, bool]:
        return self.token, self._stone_seen

    @property
    def holds_moves(self) -> bool:
        return self.token is not None

    @property
    def needs_frame_identity(self) -> bool:
        return self._after is not None

    def begin(self, token: str, cells: set[tuple[int, int]], *, started_at: float) -> None:
        self.token = token
        self.cells = cells
        self.started_at = started_at
        self._stone_seen = False

    def observe_stones(self, cell_confidences: dict, expected, *, threshold: float) -> None:
        if self.holds_moves and not self._stone_seen and expected is not None:
            # Unmasked, stone-class boxes can request darkness even when a small
            # placement never trips the hand-motion threshold. Only later dark
            # frames can supply evidence for a physical move.
            self._stone_seen = any(
                confidence >= threshold and expected[row][col] == 0
                for (row, col), confidence in cell_confidences.items()
            )

    def finish(self, token: str, *, shown_at: float, dark: bool = True) -> bool:
        if not dark or token != self.token:
            return False
        self.token = None
        self._stone_seen = False
        self._after = max(shown_at, self._after or 0)
        self.cells = set()
        return True

    def status_with_motion(self, last_motion_at: float | None) -> tuple[str | None, bool]:
        changed = bool(self.holds_moves and last_motion_at is not None and last_motion_at > self.started_at)
        return self.token, self._stone_seen or changed

    def allows_frame(self, *, camera_seq: int | None, camera_ts: float | None) -> bool:
        if self._after is not None and (
            camera_seq is None or camera_ts is None or camera_ts <= self._after or camera_seq <= self._last_camera_seq
        ):
            return False
        if camera_seq is not None:
            self._last_camera_seq = max(self._last_camera_seq, camera_seq)
        return True


def mean_detection_confidence(detections: Sequence) -> float:
    """Confidence of a board reading, shared by both vision workers.

    Zero detections on an already-located board (corners found) is a *confident
    empty* reading — return 1.0, NOT 0.0. Scoring empty as 0.0 makes an empty
    board (the tsumego "clear board" step) look permanently low-confidence, which
    slides SyncStateMachine into DEGRADED after ~10s; DEGRADED skips the setup
    check, so clearing never completes. Only genuine low-confidence *detections*
    should drive DEGRADED.
    """
    if not detections:
        return 1.0
    return sum(d.confidence for d in detections) / len(detections)


def should_feed_sync(bound: bool, monitor: bool, paused: bool) -> bool:
    return (bound or monitor) and not paused


def should_feed_sync_frame(frame_present: bool, motion_stable: bool) -> bool:
    """Ignore hand-motion frames without hiding real camera/board loss."""
    return not frame_present or motion_stable


def should_detect_moves(bound: bool, monitor: bool, paused: bool, move_armed: bool, sync_state: str) -> bool:
    if paused:
        return False
    if bound:
        return sync_state not in ("board_lost", "degraded", "calibrating", "setup_in_progress")
    # move_armed already means "轮到用户落子", so the MoveDetector (which only reacts to a stone
    # ADDED vs its setup baseline) is the authority. A placed stone flips sync synced ->
    # mismatch_warning, and a noisy reading (a real-board stone flickering as "missing") drops it
    # into capture_pending; gating strictly on "synced" starves the MoveDetector before it confirms
    # (the move then never fires — surfacing as illegal_change/capture_pending instead). Keep
    # detecting across those readable states; only board_lost/degraded/setup (unusable, or not the
    # user's turn) stay blocked.
    return monitor and move_armed and sync_state in ("synced", "mismatch_warning", "capture_pending")


def _has_usable_camera_method(camera: Any, name: str) -> bool:
    fn = getattr(camera, name, None)
    if not callable(fn):
        return False
    if hasattr(fn, "_mock_return_value"):
        from unittest.mock import DEFAULT

        return getattr(fn, "side_effect", None) is not None or getattr(fn, "_mock_return_value", DEFAULT) is not DEFAULT
    return True


def read_camera_frame(camera: Any) -> tuple[np.ndarray | None, int | None, float | None, int, Any]:
    """Read the latest frame and its identity `(frame, seq, ts, stream_generation, metadata)`."""
    if _has_usable_camera_method(camera, "read_frame_with_metadata"):
        frame, metadata = camera.read_frame_with_metadata()
        camera_seq = metadata.frame_seq if metadata is not None else None
        camera_ts = metadata.camera_read_monotonic if metadata is not None else None
        stream_generation = int(metadata.stream_generation) if metadata is not None else 0
        return frame, camera_seq, camera_ts, stream_generation, metadata
    if _has_usable_camera_method(camera, "read_frame_identified"):
        frame, camera_seq, camera_ts = camera.read_frame_identified()
        return frame, camera_seq, camera_ts, 0, None
    return camera.read_frame(), None, None, 0, None


def compute_unvoted_veto_cells(
    raw_observed: np.ndarray | None,
    stable_observed: np.ndarray | None,
    prev_board: np.ndarray | None,
) -> set[tuple[int, int, int]]:
    """Cells present in raw pre-vote observations that have not yet cleared 2-frame voting."""
    if raw_observed is None or stable_observed is None:
        return set()
    mask = (raw_observed != 0) & (stable_observed == 0)
    if prev_board is not None:
        mask = mask & (prev_board == 0)
    return {(int(r), int(c), int(raw_observed[r, c])) for r, c in zip(*np.where(mask))}


def count_neighborhood_zncc_anomalies(
    sim: np.ndarray | None,
    expected_board: np.ndarray | None,
    observed_board: np.ndarray,
    row: int,
    col: int,
    *,
    lit_points: set[tuple[int, int]] | None = None,
    reference_board: np.ndarray | None = None,
    zncc_threshold: float = 0.90,
    radius: int = 2,
) -> int:
    """Count empty non-lit cells in the (2*radius+1)x(2*radius+1) neighborhood whose ZNCC dropped/NaN."""
    if sim is None or expected_board is None:
        return 0
    gs = int(expected_board.shape[0])
    lit = lit_points or set()
    anomalies = 0
    for nr in range(max(0, row - radius), min(gs, row + radius + 1)):
        for nc in range(max(0, col - radius), min(gs, col + radius + 1)):
            if (nr, nc) == (row, col) or (nr, nc) in lit:
                continue
            if int(expected_board[nr, nc]) != 0 or int(observed_board[nr, nc]) != 0:
                continue
            if reference_board is not None and int(reference_board[nr, nc]) != 0:
                continue
            val = float(sim[nr, nc])
            if math.isnan(val) or val < zncc_threshold:
                anomalies += 1
    return anomalies


def build_move_conflict_event(
    conflict_id: str,
    conflict_candidates: Sequence[tuple[int, int, int]],
    *,
    expected_node_id: int | None,
    binding_epoch: int,
    expected_revision: int,
    observation_seq: int,
) -> dict[str, Any]:
    """Build the standardized move_conflict event payload."""
    return {
        "type": "move_conflict",
        "data": {
            "conflict_id": conflict_id,
            "candidates": [[int(r), int(c), int(clr)] for r, c, clr in conflict_candidates],
            "color": int(conflict_candidates[0][2]),
            "expected_node_id": expected_node_id,
            "binding_epoch": int(binding_epoch),
            "expected_revision": int(expected_revision),
            "observation_seq": int(observation_seq),
        },
    }


def should_suppress_same_frame_illegal_change(
    event_type_value: str,
    event_data: dict[str, Any],
    claimed_move: tuple[int, int, int] | None,
) -> bool:
    """Suppress ILLEGAL_CHANGE emitted earlier in the same frame solely for a move claimed on this frame."""
    if claimed_move is None or event_type_value != "illegal_change":
        return False
    return event_data.get("positions") == [claimed_move] and not event_data.get("missing")


def should_suppress_pending_illegal_change(
    event_type_value: str,
    event_data: dict[str, Any],
    *,
    active_leader: tuple[int, int, int] | None,
    in_conflict: bool,
    claimed_points: AbstractSet[tuple[int, int, int]],
    ambig_diverted: tuple[int, int, int] | None = None,
) -> bool:
    """Suppress premature ILLEGAL_CHANGE when MoveDetector is actively counting that exact single cell."""
    if event_type_value != "illegal_change" or active_leader is None or in_conflict:
        return False
    if event_data.get("missing"):
        return False
    positions = event_data.get("positions") or []
    if len(positions) != 1:
        return False
    pos = tuple(positions[0])
    if pos != active_leader:
        return False
    if pos in claimed_points:
        return False
    if ambig_diverted == pos:
        return False
    return True


def merge_claimed_ignore_cells(
    masked: set[tuple[int, int]] | None,
    sync: Any,
    *,
    monitor: bool,
) -> set[tuple[int, int]] | None:
    """Include still-claimed points in MoveDetector ignore_cells so bare releases cannot spin."""
    if monitor:
        return masked
    raw_claimed = getattr(sync, "_claimed_points", None)
    if not isinstance(raw_claimed, (set, frozenset, list, tuple)) or not raw_claimed:
        return masked
    claimed = {(int(r), int(c)) for r, c, _clr in raw_claimed}
    return (masked | claimed) if masked else claimed


def record_diag_frame(
    diag_ring: Any,
    *,
    observation_seq: int,
    stream_generation: int,
    frame_seq: int | None,
    exposure_ok: bool,
    motion_still: bool,
    delta_count: int,
    pending_move: tuple[int, int, int] | None,
) -> None:
    """Append one compact frame summary to a bounded diagnostic ring buffer."""
    if diag_ring is None:
        return
    diag_ring.append(
        {
            "observation_seq": int(observation_seq),
            "stream_generation": int(stream_generation),
            "frame_seq": int(frame_seq) if frame_seq is not None else None,
            "exposure_ok": bool(exposure_ok),
            "motion_still": bool(motion_still),
            "delta_count": int(delta_count),
            "pending_move": tuple(int(x) for x in pending_move) if pending_move is not None else None,
        }
    )


def emit_diag_log(logger: Any, event_name: str, diag_ring: Any, **details: Any) -> None:
    """Emit structured diagnostic context from the recent frame ring buffer."""
    recent = list(diag_ring) if diag_ring is not None else []
    logger.info("vision_diag event=%s details=%s recent_frames=%s", event_name, details, recent)


def move_event(bound: bool, row: int, col: int, color: int):
    if bound:
        # No observation_seq passed -> defaults to 0 -> "never stamped". The submit-time
        # presence re-check in server.py's _handle_confirmed_move deliberately skips
        # unstamped moves (seq 0 has no reference observation to compare against). This
        # branch is unreachable in production today (both call sites only invoke this
        # with bound=False), but if that ever changes, stamp a real observation_seq here.
        return ConfirmedMove(col=col, row=row, color=color)
    return {"type": "move_confirmed", "data": {"row": row, "col": col, "color": color}}


def unrelated_missing_expected_cells(
    expected_board: np.ndarray | None,
    observed_board: np.ndarray | None,
    row: int,
    col: int,
    color: int,
) -> set[tuple[int, int]]:
    """Return expected stones missing from ``observed_board`` that are not legal captures of ``(row, col, color)``."""
    if expected_board is None or observed_board is None:
        return set()
    missing = {(int(r), int(c)) for r, c in zip(*np.where((expected_board != EMPTY) & (observed_board == EMPTY)))}
    if not missing:
        return set()
    return missing - candidate_capture_exempt_cells(expected_board, observed_board, [(row, col, color)])


def log_ambiguous_confirmation(
    logger: Any,
    *,
    row: int,
    col: int,
    conf: float,
    gate: float,
    required_frames: int,
    observed_frames: int,
    suspicion: int,
    reason: str,
) -> None:
    """Log ambiguous routing with reason-accurate wording."""
    if reason == "low_confidence":
        logger.info(
            "move at (%d,%d) confirmed but peak conf %.2f < %.2f — ambiguous prompt; "
            "required_frames=%d observed_frames=%d suspicion=%d reason=%s",
            row,
            col,
            conf,
            gate,
            required_frames,
            observed_frames,
            suspicion,
            reason,
        )
    else:
        logger.info(
            "move at (%d,%d) confirmed but diverted (%s) — ambiguous prompt; "
            "peak_conf=%.2f gate=%.2f required_frames=%d observed_frames=%d suspicion=%d reason=%s",
            row,
            col,
            reason,
            conf,
            gate,
            required_frames,
            observed_frames,
            suspicion,
            reason,
        )


def filter_promoter_candidates(
    top: dict[tuple[int, int], tuple[float, int]],
    *,
    add_threshold: float,
    stable_board: np.ndarray,
    expected_board: np.ndarray | None,
    masked: set[tuple[int, int]] | None,
    expected_color: int | None = None,
    ref_disagree: np.ndarray | None = None,
) -> dict[tuple[int, int], tuple[float, int]]:
    """Filter sub-add cell_top detections for AmbiguousPromoter consistently across workers."""
    return {
        cell: v
        for cell, v in top.items()
        if v[0] < add_threshold
        and (expected_color is None or int(v[1]) + 1 == expected_color)
        and int(stable_board[cell[0]][cell[1]]) == EMPTY
        and (expected_board is None or int(expected_board[cell[0]][cell[1]]) == EMPTY)
        and not (masked and cell in masked)
        # 参考帧正在否决这一格 ⇒ 那里的像素与拍参考时逐点相同 ⇒ **没有新东西落上去**。
        # 「持续存在」正是反光的特征(它不会动),提升器把它当成了「是真子」的证据,于是
        # 一个 0.33 的检测绕过否决进了盘面 —— 2026-09-24 实测 (18,12) 两局复现,
        # refcheck 已经 `zncc=1.00 held=7/10` 连否,紧接着就是 ambiguous promotion。
        # 这不会堵死提升器存在的理由(低置信度真子唯一的通道):真子会改变像素,
        # 参考帧根本不会否决它。
        and not (ref_disagree is not None and bool(ref_disagree[cell[0]][cell[1]]))
    }
