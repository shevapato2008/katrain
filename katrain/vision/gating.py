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

from typing import Sequence

from katrain.vision.ipc import ConfirmedMove


class HintObservationGate:
    """Allow masked observations while a lamp is on, then confirm only from fresh frames."""

    def __init__(self):
        self.token: str | None = None
        self.cells: set[tuple[int, int]] = set()
        self.started_at = 0.0
        self._stone_seen = False
        self._retired_token: str | None = None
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
        self._retired_token = None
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
        if token != self.token and not (dark and token == self._retired_token):
            return False
        self.token = None
        self._retired_token = None if dark else token
        self._stone_seen = False
        self._after = max(shown_at, self._after or 0)
        if dark:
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
        return True
    # move_armed already means "轮到用户落子", so the MoveDetector (which only reacts to a stone
    # ADDED vs its setup baseline) is the authority. A placed stone flips sync synced ->
    # mismatch_warning, and a noisy reading (a real-board stone flickering as "missing") drops it
    # into capture_pending; gating strictly on "synced" starves the MoveDetector before it confirms
    # (the move then never fires — surfacing as illegal_change/capture_pending instead). Keep
    # detecting across those readable states; only board_lost/degraded/setup (unusable, or not the
    # user's turn) stay blocked.
    return monitor and move_armed and sync_state in ("synced", "mismatch_warning", "capture_pending")


def move_event(bound: bool, row: int, col: int, color: int):
    if bound:
        # No observation_seq passed -> defaults to 0 -> "never stamped". The submit-time
        # presence re-check in server.py's _handle_confirmed_move deliberately skips
        # unstamped moves (seq 0 has no reference observation to compare against). This
        # branch is unreachable in production today (both call sites only invoke this
        # with bound=False), but if that ever changes, stamp a real observation_seq here.
        return ConfirmedMove(col=col, row=row, color=color)
    return {"type": "move_confirmed", "data": {"row": row, "col": col, "color": color}}
