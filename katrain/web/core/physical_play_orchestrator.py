"""PhysicalPlayOrchestrator — drives the physical LED board from authoritative game state.

Design (PRD R2 / feasibility §4.1):
- Backend-owned: LEDs are physical-device state; the frontend may refresh or disconnect.
- Reconciliation, not events: each tick diffs the digital board (latest game_update)
  against the observed board (vision) and writes the LED batch. One loop covers AI-move
  lamps, capture lamps, undo restore, handicap guidance and leftover-stone cleanup.
- Event-source abstraction (PRD R8.1 / Q5): the ONLY input is the game_update state dict.
  A remote opponent (phase 2) or a second human produces identical updates — zero changes.
- Threading: callbacks capture their binding source and marshal to the event loop.
  The current authority is read and queued under the existing game commit lock;
  all physical-state mutations run on the event loop.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Callable, Dict, Hashable, List, Optional, Tuple

import numpy as np

from katrain.vision.service import VisionService
from katrain.vision.sync import game_state_stones_to_board
from katrain.web.core.led_service import HINT_COLORS, HintLighting
from katrain.web.core.physical_play import BLACK, EMPTY, WHITE, LedPlanner, PhysicalPlayConfig

logger = logging.getLogger("katrain_web.physical_play")


def capture_vision_source(vision, session_id, session):
    return vision.capture_binding_source(session_id, session) if isinstance(vision, VisionService) else None


def vision_source_is_current(vision, source) -> bool:
    return not isinstance(vision, VisionService) if source is None else vision.source_is_current(source)


def publish_current_expected(vision, session_id, session, source, *, force_rearm=False):
    """Fallback uses the same authority critical section as the orchestrator publisher."""
    with getattr(session.katrain, "ai_ladder_commit_lock", nullcontext()):
        if not vision_source_is_current(vision, source):
            return False
        state = (
            session.last_state if getattr(session, "game_type", None) == "pvp_lobby" else session.katrain.get_state()
        )
        if not state or "stones" not in state:
            return False
        if isinstance(vision, VisionService):
            return vision.publish_expected_from_stones(
                source,
                state["stones"],
                state.get("board_size", [19, 19])[0],
                expected_node_id=state.get("current_node_id"),
                expected_player=state.get("player_to_move"),
                force_rearm=force_rearm,
            )
        vision.set_expected_from_stones(state["stones"], expected_node_id=state.get("current_node_id"))
        return True


@dataclass
class _RankedHint:
    lighting: HintLighting
    position_is_current: Callable[[], bool]
    report: bool
    binding: str | None
    source: object
    state_identity: tuple[str | None, int | None]
    camera_token: str | None = None
    revoked: bool = False
    attempted_at: float | None = None
    blackout_confirmed: bool = False


class PhysicalPlayOrchestrator:
    # Pause-reason constants (M2 refactor). Task 8 adds "awaiting_removal" the same
    # way — a single _add_pause_reason(...) call, no change needed here or in
    # _sync_pause_state.
    PAUSE_REASON_LAG = "lag"
    PAUSE_REASON_HINT = "hint"  # legacy blink only
    HINT_POLL_S = 0.03
    HINT_CAMERA_ARM_S = 1.5
    HINT_TAKEOVER_ACK_S = 1.5
    PAUSE_REASON_ENGINE_ERROR = "engine_error"  # Task 7 (B5/M1/M4)
    PAUSE_REASON_REMOTE_DISCONNECTED = "remote_disconnected"
    PAUSE_REASON_AWAITING_REMOVAL = "awaiting_removal"  # Task 8 (B4/M5/D8)
    # A finished game must stop comparing the physical board against a frozen expected
    # board. Measured on RK3562 2026-09-20: a game that ended 15.5 min into the session
    # kept vision bound for another 26 min, producing 732 refused moves and 191 of the
    # session's 244 mismatch dialogs — 78% of the whole storm, at a mean detection
    # confidence HIGHER than during play. Suspend the game tick and its frame demand
    # without unbinding; actually clearing a result can bring the board back to life.
    PAUSE_REASON_GAME_OVER = "game_over"

    def __init__(
        self,
        *,
        config: PhysicalPlayConfig,
        led,  # LedService | None (None => plan/gate only, no serial writes)
        vision,  # VisionService
        session_manager,
        touch_led_activity: Callable[[], None] = lambda: None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self._led = led
        self._vision = vision
        self._manager = session_manager
        self._touch = touch_led_activity
        self._clock = clock

        self._planner = LedPlanner(config)
        self._session_id: Optional[str] = None
        self._session = None
        self._binding_source = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._wake_event: Optional[asyncio.Event] = None
        self._orig_callback = None
        self._latest_state: Optional[Dict] = None
        self._scoped_restore_state: Optional[Dict] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._last_points: Optional[List[Dict]] = None
        self._caught_up = True
        self._pause_reasons: set[str] = set()  # {"lag", "hint", ...} -- see _sync_pause_state
        self._suspended = False  # cached: tick body suspended (derived from _pause_reasons)
        self._paused_sent: Optional[bool] = None  # last pause state sent to the worker
        self._hint_task: Optional[asyncio.Task] = None
        self._ranked_hint: Optional[_RankedHint] = None
        self._ranked_hint_lock = asyncio.Lock()
        self._ranked_hint_task: Optional[asyncio.Task] = None
        self._attention_task: Optional[asyncio.Task] = None
        self._attention_source: Optional[str] = None
        self._attention_seen: Dict[str, Tuple[Tuple[int, int], ...]] = {}
        self._attention_restore_points: List[Dict] = []
        self._behind_since: Optional[float] = None
        self._reminded = False
        self._escalated = False
        self._last_assert_ts: Optional[float] = None  # last actual LED write (review A)
        self._engine_error_context: Optional[dict] = None  # {"coords", "recovery_token"} (Task 8 consumes)
        self._awaiting_removal_context: Optional[dict] = None  # {"coords", "stable_count", "last_remind_ts"}

    # -- lifecycle -----------------------------------------------------------

    def _ensure_wake_event(self) -> Optional[asyncio.Event]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if self._wake_event is None or self._loop is not loop or self._loop.is_closed():
            self._loop = loop
            self._wake_event = asyncio.Event()
        return self._wake_event

    def _wake(self) -> None:
        event = self._wake_event
        loop = self._loop
        if event is None or loop is None or loop.is_closed():
            return
        try:
            on_loop = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if on_loop:
            event.set()
        else:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def on_bind(self, session_id: str, session) -> None:
        """Attach to a session: wrap its (single-slot) state callback, seed state,
        start the tick loop. Called from the vision bind endpoint (Task 6).
        Idempotent for the same session (the frontend double-binds today, review M1)."""
        source = capture_vision_source(self._vision, session_id, session)
        if session_id == self._session_id and session is self._session and source == self._binding_source:
            return
        self._invalidate_ranked_hint()
        self.on_unbind()
        self._session_id = session_id
        self._session = session
        self._binding_source = source
        prev_loop = self._loop
        event = self._ensure_wake_event()
        if event is None:
            self._loop = None
            self._wake_event = None
        self._planner.reset()
        self._orig_callback = session.katrain.update_state_callback
        orig = self._orig_callback

        def wrapped(state, _orig=orig):
            if _orig:
                _orig(state)
            self.on_game_state(state, source=source)

        session.katrain.update_state_callback = wrapped
        self.on_game_state(None, source=source)
        if event is not None and (self._task is None or self._task.done() or prev_loop is not self._loop):
            self._stopping = False
            self._task = self._loop.create_task(self._run())
        self._wake()

    def on_unbind(self) -> None:
        """Detach: restore callback, cancel hint, blank the lamps (R2.5)."""
        if self._session_id is not None:
            self._invalidate_ranked_hint()
        # Mark detached before cancelling a transient blink so its cleanup cannot
        # briefly restore old game guidance on a board that is being unbound.
        self._session_id = None
        self._binding_source = None
        self.dismiss_attention()
        self._attention_seen.clear()
        self.dismiss_hint()
        if self._session is not None:
            self._session.katrain.update_state_callback = self._orig_callback
        self._session = None
        self._orig_callback = None
        self._latest_state = None
        self._caught_up = True
        self._pause_reasons.clear()  # unbind drops EVERY reason (hint/lag/future ones)
        self._behind_since = None
        self._reminded = False
        self._escalated = False
        self._engine_error_context = None
        self._awaiting_removal_context = None
        self._sync_pause_state()  # resume detection if we had it paused
        self._apply_points([])

    async def shutdown(self) -> None:
        self._stopping = True
        self.on_unbind()
        if self._ranked_hint is not None:
            await self.dismiss_ranked_hint(owner=self._ranked_hint.lighting.owner)
        if self._task is not None:
            task = self._task
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                if not task.cancelled():
                    raise
            self._task = None
        self._wake_event = None
        self._loop = None

    # -- inputs ----------------------------------------------------------------

    @property
    def binding_source(self):
        return self._binding_source

    def source_is_current(self, source) -> bool:
        if source is not None and hasattr(self._manager, "get_session"):
            try:
                if self._manager.get_session(source.session_id) is not source.session:
                    return False
            except KeyError:
                return False
        return (
            self._session_id is not None
            and source == self._binding_source
            and vision_source_is_current(self._vision, source)
        )

    def on_game_state(self, state: Dict | None, *, source=None, force_rearm=False) -> None:
        """Apply captured sources on the loop, rereading current digital authority."""
        if self._session_id is None or not self.source_is_current(source):
            return
        loop = self._loop
        if loop is not None:
            if loop.is_closed():
                return
            try:
                on_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                on_loop = False
            if not on_loop:
                try:
                    loop.call_soon_threadsafe(lambda: self.on_game_state(state, source=source, force_rearm=force_rearm))
                except RuntimeError:
                    pass
                return
        lock = (
            getattr(self._session.katrain, "ai_ladder_commit_lock", nullcontext()) if self._session else nullcontext()
        )
        with lock:
            if not self.source_is_current(source):
                return
            if self._scoped_restore_state is not None:
                # The guarded recovery callback publishes this exact snapshot to the
                # runtime/UI. It must not dismiss unrelated pause reasons as a side effect.
                self._latest_state = self._scoped_restore_state
                return
            if self._session is not None:
                state = (
                    self._session.last_state
                    if getattr(self._session, "game_type", None) == "pvp_lobby"
                    else self._session.katrain.get_state()
                )
            if not state:
                return
            self._apply_game_state(state)
            try:
                if isinstance(self._vision, VisionService):
                    self._vision.publish_expected_from_stones(
                        source,
                        state["stones"],
                        state["board_size"][0],
                        expected_node_id=state.get("current_node_id"),
                        expected_player=state.get("player_to_move"),
                        force_rearm=force_rearm,
                    )
                else:
                    self._vision.set_expected_from_stones(
                        state["stones"],
                        state["board_size"][0],
                        expected_node_id=state.get("current_node_id"),
                    )
            except Exception as exc:
                logger.debug("expected-board push failed: %s", exc)
            self._wake()

    @staticmethod
    def _game_is_over(state: Dict) -> bool:
        return bool(state.get("terminal_result") or state.get("end_result")) and not state.get("awaiting_count")

    @staticmethod
    def _game_position_identity(state: Dict | None) -> tuple[str | None, int | None]:
        return (None, None) if state is None else (state.get("game_id"), state.get("current_node_id"))

    def _apply_game_state(self, state: Dict) -> None:
        prev_state = self._latest_state
        prev_identity = self._game_position_identity(prev_state)
        next_identity = self._game_position_identity(state)
        if prev_state is None:
            board_changed = False
        elif prev_identity == (None, None) or next_identity == (None, None):
            board_changed = prev_state.get("stones") != state.get("stones")
        else:
            board_changed = next_identity != prev_identity
        prev_ended = bool(prev_state and self._game_is_over(prev_state))
        self._latest_state = state
        hint = self._ranked_hint
        # This runs under runtime commit locks. Full position validators may
        # themselves acquire session locks, so use only the published identity here.
        if hint is not None and not hint.report and hint.state_identity != next_identity:
            self._invalidate_ranked_hint()
        ended = self._game_is_over(state)
        local_confirm = state.get("game_type") == "pvp_local" and not ended and not state.get("awaiting_count")
        if hasattr(self._vision, "set_game_over"):
            self._vision.set_game_over(ended, source=self._binding_source)
        if hasattr(self._vision, "set_local_confirmation_mode"):
            self._vision.set_local_confirmation_mode(
                local_confirm, session_id=self._session_id, game_id=state.get("game_id")
            )
        if state.get("game_type") == "pvp_lobby" and self.PAUSE_REASON_REMOTE_DISCONNECTED in self._pause_reasons:
            self._caught_up = True
            self._remove_pause_reason(self.PAUSE_REASON_REMOTE_DISCONNECTED)
        # `end_result` alone is NOT the end: after two passes the result is already
        # written while `awaiting_count` is still true, and the board is still live for
        # counting. Pausing on `end_result` would let one glare phantom kill vision
        # mid-count. The game-level terminal_result survives history navigation; only
        # actually clearing the final result (legacy undo) can reopen processing.
        if ended:
            self._add_pause_reason(self.PAUSE_REASON_GAME_OVER)
            # 一局已经结束就不再欠任何落子/提子 ⇒ lag 没有意义了。而且清它的是 `_tick_once`,
            # 那一步被 `_suspended`(game_over 就会置真)挡住 ⇒ 不在这里清掉,lag 会永远留着。
            if self.PAUSE_REASON_REMOTE_DISCONNECTED not in self._pause_reasons:
                self._set_caught_up(True)
            else:
                self._remove_pause_reason(self.PAUSE_REASON_LAG)
        else:
            self._remove_pause_reason(self.PAUSE_REASON_GAME_OVER)
        if local_confirm:
            self.dismiss_attention()
            self._set_caught_up(True)
            self._apply_points([])
        elif (board_changed or (ended and not prev_ended)) and self._attention_task is not None:
            self.dismiss_attention()

    @property
    def board_caught_up(self) -> bool:
        """False while the physical board still owes a placement/removal (Q4 gate)."""
        return self._caught_up

    def resync(self) -> None:
        """User-triggered recovery from a stuck removal / mismatch_warning (kiosk
        "重置识别", escalation "已按指示恢复"). Re-baselines vision to the CURRENT
        digital board — discarding a camera phantom that latched a missing_anomaly /
        MISMATCH_WARNING — and drops the planner's stuck removal so an un-clearable
        removal stops gating move injection. Detection resumes immediately, with no
        30s/120s escalation wait.

        Safe without a bound session (research mode): degrades to a plain sync reset."""
        self._invalidate_ranked_hint()
        state = self._latest_state
        if state is None:
            # No bound game yet: degrade to a plain physical-adopt reset.
            try:
                self._vision.reset_sync()
            except Exception as e:  # never let a recovery tap raise
                logger.debug("resync: reset_sync failed: %s", e)
            return

        board_size = state["board_size"][0]
        expected = np.asarray(game_state_stones_to_board(state["stones"], board_size))
        try:
            # ONE atomic command: sync re-baselines to the digital board (mismatch clears
            # against digital) while the MoveDetector baselines to the digital∪physical
            # UNION — so a still-present leftover / glare-washed stone is not re-injected as
            # a move when detection resumes. (A separate expected-push would re-baseline the
            # detector to bare digital and re-inject the leftover.)
            self._vision.reset_sync(expected=expected)
        except Exception as e:
            logger.debug("resync: reset_sync failed: %s", e)

        # Drop the planner's stuck removal so an un-clearable removal stops gating moves;
        # a still-present stone re-surfaces as a non-gating blue cleanup lamp next tick.
        self._planner.reconcile(expected)

        # Release the move-detection pause NOW and reset the lag timers so the
        # reminder/escalation flow re-arms cleanly on the next genuine lag.
        self._set_caught_up(True)
        self._behind_since = None
        self._reminded = False
        self._escalated = False

        # Force the next tick to re-emit lamps (the dedupe would otherwise suppress the
        # now-changed plan) so a stale blue lamp clears.
        self._last_points = None
        self._wake()

    async def restore_scoped(self, session_id: str, game_id: str, *, timeout: float = 8.0) -> Dict:
        """Republish fresh bound authority and await its exact physical equality.

        Unlike legacy resync this never adopts the observed board or plays a move.
        No thread lock is held across the worker acknowledgement wait.
        """
        from fastapi import HTTPException

        vision, source, session = self._vision, self._binding_source, self._session
        if not isinstance(vision, VisionService) or vision._worker is None:
            raise HTTPException(status_code=503, detail="Vision worker is unavailable")
        if session is None or source is None or session_id != self._session_id:
            raise HTTPException(status_code=409, detail="Vision binding changed")
        deadline = asyncio.get_running_loop().time() + timeout
        recovery = None
        published = None
        try:
            while True:
                with getattr(session.katrain, "ai_ladder_commit_lock", nullcontext()):
                    if vision._worker is None:
                        raise HTTPException(status_code=503, detail="Vision worker is unavailable")
                    if not self.source_is_current(source) or (recovery is not None and recovery.invalidated):
                        raise HTTPException(status_code=409, detail="Vision binding or game changed")
                    state = (
                        session.last_state
                        if getattr(session, "game_type", None) == "pvp_lobby"
                        else session.katrain.get_state()
                    )
                    if not state or state.get("game_id") != game_id:
                        raise HTTPException(status_code=409, detail="Vision game changed")
                    if recovery is None:
                        self._invalidate_ranked_hint()
                        try:
                            recovery = vision.begin_expected_recovery(source)
                        except ValueError as exc:
                            raise HTTPException(status_code=409, detail=str(exc)) from exc
                    expected = game_state_stones_to_board(state["stones"], state["board_size"][0])
                    target = (state.get("current_node_id"), expected.shape, expected.tobytes())
                    if target != published:
                        # Current runtime callback owns canonical and client publication.
                        # Its orchestrator wrapper must use this same captured snapshot.
                        if not self.source_is_current(source):
                            raise HTTPException(status_code=409, detail="Vision binding or game changed")
                        self._scoped_restore_state = state
                        try:
                            callback = session.katrain.update_state_callback
                            if callable(callback):
                                callback(state)
                        finally:
                            self._scoped_restore_state = None
                        if not self.source_is_current(source):
                            raise HTTPException(status_code=409, detail="Vision binding or game changed")
                        self._latest_state = state
                        vision.publish_expected_from_stones(
                            source,
                            state["stones"],
                            state["board_size"][0],
                            expected_node_id=state.get("current_node_id"),
                            expected_player=state.get("player_to_move"),
                            force_rearm=True,
                        )
                        self._planner.reconcile(expected)
                        self._set_caught_up(True)
                        self._behind_since = None
                        self._reminded = self._escalated = False
                        self._last_points = None
                        published = target
                        self._wake()
                    if vision.recovery_acknowledged(recovery, state.get("current_node_id")):
                        return {
                            "ok": True,
                            "recovery_id": recovery.recovery_id,
                            "session_id": session_id,
                            "game_id": game_id,
                            "current_node_id": state.get("current_node_id"),
                        }
                    recovery.wake.clear()
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise HTTPException(status_code=504, detail="Vision recovery timed out")
                try:
                    await asyncio.wait_for(recovery.wake.wait(), remaining)
                except asyncio.TimeoutError as exc:
                    raise HTTPException(status_code=504, detail="Vision recovery timed out") from exc
        finally:
            if recovery is not None:
                vision.finish_expected_recovery(recovery)

    def enter_engine_error(self, coords: Tuple[int, int], recovery_token: str) -> None:
        """Task 7 hand-off: the poller's engine_recovery episode tripped its
        attempts threshold. Suspends the tick AND pauses move detection (same
        aggregation as hint/lag, via _add_pause_reason) so the physical stone that
        triggered the failing tunnel call stops being re-confirmed and retried.
        Stores `coords`/`recovery_token` for Task 8/9's dismiss-dialog endpoint."""
        self._engine_error_context = {"coords": coords, "recovery_token": recovery_token}
        self._add_pause_reason(self.PAUSE_REASON_ENGINE_ERROR)

    def clear_engine_error(self) -> None:
        """Counterpart of enter_engine_error: resumes detection (unless another
        reason is still active) once the recovery dialog is dismissed/resolved."""
        self._engine_error_context = None
        self._remove_pause_reason(self.PAUSE_REASON_ENGINE_ERROR)
        self._wake()

    def enter_remote_disconnected(self) -> None:
        """Hold physical detection and clear guidance until a central state arrives."""
        self._caught_up = False
        self._add_pause_reason(self.PAUSE_REASON_REMOTE_DISCONNECTED)
        self._apply_points([])

    @property
    def remote_disconnected(self) -> bool:
        return self.PAUSE_REASON_REMOTE_DISCONNECTED in self._pause_reasons

    def enter_awaiting_removal(self, coords: Tuple[int, int]) -> None:
        """Task 8 (B4/M5/D8): the recovery dialog's "cancel" hand-off. `coords` are
        GTP/board space (col, row0=bottom) — same convention as `enter_engine_error`
        and the `physical_engine_error` broadcast; converted to vision-grid
        (row0=top) internally by `_tick_awaiting_removal`.

        Replaces the engine_error pause reason with awaiting_removal (add-then-remove
        order keeps the aggregate non-empty throughout, so _sync_pause_state never
        fires a spurious resume+re-pause blip) — the failure record is gone (the
        caller already consumed it via the tracker's CAS), so there's no more retry
        story, only "wait for the physical stone to come off"."""
        self._awaiting_removal_context = {
            "coords": coords,
            "stable_count": 0,
            "last_remind_ts": self._clock(),
        }
        self._add_pause_reason(self.PAUSE_REASON_AWAITING_REMOVAL)
        self._remove_pause_reason(self.PAUSE_REASON_ENGINE_ERROR)
        self._engine_error_context = None
        self._wake()

    def clear_awaiting_removal(self) -> None:
        """Counterpart of enter_awaiting_removal: resumes detection (unless another
        reason is still active) once the stability gate resolves or the session
        unbinds."""
        self._awaiting_removal_context = None
        self._remove_pause_reason(self.PAUSE_REASON_AWAITING_REMOVAL)
        self._wake()

    def _add_pause_reason(self, reason: str) -> None:
        """Add a suspension reason (M2). Idempotent: a reason already present is a
        no-op, so re-adding it never re-triggers _sync_pause_state or its IPC call."""
        if reason in self._pause_reasons:
            return
        self._pause_reasons.add(reason)
        self._invalidate_ranked_hint()
        self._sync_pause_state()

    def _remove_pause_reason(self, reason: str) -> None:
        """Remove a suspension reason (M2). Idempotent counterpart of _add_pause_reason
        — removing an absent reason is a no-op. Other reasons still in the set keep
        the tick/detection paused (this is the fix for review M2: a shared boolean
        used to let one reason's dismissal wrongly resume everything)."""
        if reason not in self._pause_reasons:
            return
        self._pause_reasons.discard(reason)
        self._sync_pause_state()

    def _set_caught_up(self, caught_up: bool) -> None:
        """Translate the board catch-up flag into the "lag" pause reason. Kept as a
        single call site so every _caught_up assignment stays in sync with the set."""
        self._caught_up = caught_up
        if caught_up:
            self._remove_pause_reason(self.PAUSE_REASON_LAG)
        else:
            self._add_pause_reason(self.PAUSE_REASON_LAG)

    def _sync_pause_state(self) -> None:
        """Single aggregation point (M2) for BOTH suspension effects, derived from
        self._pause_reasons:
          (a) self._suspended — gates the tick body (_run/_tick_once). Any reason
              OTHER than pure lag suspends the tick (hint does; Task 7's engine_error
              will too). Lag ALONE never suspends the tick — the tick itself is what
              re-evaluates catch-up and clears the lag reason, so stopping it would
              make lag un-recoverable.
          (b) the worker's move-detection pause (Q4 redesign + hint) — paused while
              any nonterminal reason is active. Terminal has a binding-only demand gate,
              so independent monitor/setup consumers can still run. While paused, the
              worker produces NO ConfirmedMove — this replaces the unsound 'hold a confirmed move' design (MoveDetector
              advances its baseline at confirm time, so held moves could go
              stale/corrupt — review Blocker 1). A premature user stone simply stays
              unconfirmed and is picked up naturally after resume, against the
              baseline force-synced by the expected-board push.
        The IPC call to vision is only made when the boolean actually changes
        (self._paused_sent), so combining/dropping reasons that don't flip the
        aggregate never re-sends a duplicate pause/resume."""
        self._suspended = bool(self._pause_reasons - {self.PAUSE_REASON_LAG})
        # Terminal processing has its own demand gate. It must not leave an unrelated
        # monitor/setup paused merely because the finished game remains bound.
        desired = bool(self._pause_reasons - {self.PAUSE_REASON_GAME_OVER})
        if desired == self._paused_sent:
            return
        self._paused_sent = desired
        if hasattr(self._vision, "pause_detection"):  # lands in Task 7
            if desired:
                self._vision.pause_detection()
            else:
                self._vision.resume_detection()

    # -- tick loop ---------------------------------------------------------------

    def _can_clear_terminal_lamps(self) -> bool:
        """Allow `_tick_once` to clear lamps when only GAME_OVER suspends the loop."""
        state = self._latest_state
        return (
            self._pause_reasons == {self.PAUSE_REASON_GAME_OVER}
            and self._ranked_hint is None
            and state is not None
            and bool(state.get("end_result") or self._game_is_over(state))
        )

    def _run_iteration(self) -> None:
        if self._session_id is None:
            return
        # A terminal state must release recovery pauses before the two
        # early-return paths below; otherwise lamps and detection remain
        # stuck until the user leaves the page.
        try:
            self._release_recovery_on_game_end()
        except Exception as e:  # defensive: LED problems must not kill the loop
            logger.warning("physical-play game-end release error: %s", e)
        # Task 8: awaiting_removal is a member of _pause_reasons (so
        # detection stays paused and _suspended is True, like engine_error/
        # hint), but the tick loop must keep running a NARROW board-equality
        # check instead of either the full reconciliation OR nothing —
        # dispatch here, before the _suspended gate below.
        if self.PAUSE_REASON_AWAITING_REMOVAL in self._pause_reasons:
            try:
                self._tick_awaiting_removal()
            except Exception as e:  # defensive: LED problems must not kill the loop
                logger.warning("physical-play awaiting-removal tick error: %s", e)
            return
        if self._attention_task is not None:
            return
        if self._suspended and not self._can_clear_terminal_lamps():
            return
        try:
            self._tick_once()
        except Exception as e:  # defensive: LED problems must not kill the loop
            logger.warning("physical-play tick error: %s", e)

    async def _run(self) -> None:
        event = self._ensure_wake_event()
        try:
            while not self._stopping:
                if event is not None:
                    event.clear()
                self._run_iteration()
                if self._stopping:
                    break
                if event is None:
                    await asyncio.sleep(self.config.tick_interval_s)
                    continue
                wait_task = asyncio.create_task(event.wait())
                try:
                    done, _ = await asyncio.wait({wait_task}, timeout=self.config.tick_interval_s)
                    if not done:
                        wait_task.cancel()
                        await asyncio.wait({wait_task})
                except BaseException:
                    if not wait_task.done():
                        wait_task.cancel()
                    raise
        except asyncio.CancelledError:
            pass

    def _reassert_if_due(self) -> None:
        # Review A: periodically re-send a non-empty lamp state so the 300s LED idle
        # failsafe — and manual clears / serial reconnects — can't strand a dark lamp
        # while the plan is unchanged (the dedupe below would otherwise never re-send).
        if (
            self._last_points
            and self._last_assert_ts is not None
            and self._clock() - self._last_assert_ts > self.config.led_reassert_interval_s
        ):
            self._last_points = None

    def _tick_once(self) -> None:
        if self._attention_task is not None or self._ranked_hint is not None:
            return
        state = self._latest_state
        if not state:
            return
        if state.get("end_result") or self._game_is_over(state):
            self._set_caught_up(True)
            self._apply_points([])
            return
        if state.get("game_type") == "pvp_local" and not state.get("end_result") and not state.get("awaiting_count"):
            # No continuous inference/LED reconciliation between confirmations.
            # The local controller validates placement and all captures before commit.
            return
        if self._suspended:
            return
        board_size = state["board_size"][0]
        expected = np.asarray(game_state_stones_to_board(state["stones"], board_size))
        self._planner.set_context(
            guided_colors=self._guided_colors_from_state(state),
            setup_cells=self._setup_cells_from_state(state, board_size),
        )
        self._planner.on_expected(expected)
        observed = self._vision.get_detected_board()
        if observed is None:
            plan = self._planner.plan_without_observation(expected)
            if plan.points:
                self._set_caught_up(plan.caught_up)
                self._reassert_if_due()
                self._apply_points(plan.points)
            return
        plan = self._planner.tick(expected, np.asarray(observed))
        self._set_caught_up(plan.caught_up)
        self._reassert_if_due()
        self._apply_points(plan.points)
        self._maybe_remind(plan)

    def _tick_awaiting_removal(self) -> None:
        """Task 8's narrow tick (dispatched by `_run` instead of `_tick_once` while
        PAUSE_REASON_AWAITING_REMOVAL is active). Resolution gate: the observed board
        equals the digital board (which implies the target cell is empty — the failed
        move never landed digitally) for `awaiting_removal_stable_ticks` CONSECUTIVE
        ticks. A wrong-cell removal, a replace-after-remove, or the target simply
        staying occupied are all covered by the SAME equality check (any of them
        breaks the equality, resetting the counter to 0) — no separate branches
        needed for the review's three non-resolving scenarios.

        Guidance: a blue 'remove' lamp on the target cell while it's still occupied
        (reuses `_apply_points`, same as the main tick); cleared once removed. A
        reminder re-broadcasts every `awaiting_removal_remind_interval_s` while still
        waiting, for the frontend to re-prompt the user."""
        if self._attention_task is not None:
            return
        ctx = self._awaiting_removal_context
        if ctx is None:
            return
        state = self._latest_state
        if not state:
            return
        observed = self._vision.get_detected_board()
        if observed is None:
            return  # board not visible: hold current state, try again next tick
        board_size = state["board_size"][0]
        expected = np.asarray(game_state_stones_to_board(state["stones"], board_size))
        observed_arr = np.asarray(observed)
        col, gtp_row = ctx["coords"]
        vr, vc = board_size - 1 - int(gtp_row), int(col)
        target_clear = bool(observed_arr[vr, vc] == EMPTY)
        board_matches = bool(np.array_equal(observed_arr, expected))
        stable = target_clear and board_matches
        ctx["stable_count"] = ctx["stable_count"] + 1 if stable else 0

        self._apply_points([] if target_clear else [{"row": vr, "col": vc, "color": "remove"}])

        if ctx["stable_count"] >= self.config.awaiting_removal_stable_ticks:
            self._complete_awaiting_removal()
            return

        now = self._clock()
        if now - ctx["last_remind_ts"] >= self.config.awaiting_removal_remind_interval_s:
            ctx["last_remind_ts"] = now
            self._manager.broadcast_to_session(
                self._session_id,
                {
                    "type": "physical_awaiting_removal_reminder",
                    "data": {"row": vr, "col": vc},
                },
            )

    def _complete_awaiting_removal(self) -> None:
        """Stability gate satisfied: re-baseline vision to the (already-matching)
        digital board via the existing `resync()` — reusing it rather than a bespoke
        reset keeps the removal-pending/planner state consistent with every other
        recovery path — then drop the reason (resumes detection) and tell the
        frontend to close the waiting UI."""
        self.resync()
        self.clear_awaiting_removal()
        self._manager.broadcast_to_session(
            self._session_id,
            {"type": "physical_engine_error_resolved"},
        )

    def _release_recovery_on_game_end(self) -> bool:
        """Release engine recovery pauses and clear lamps once the game ends."""
        state = self._latest_state
        if not state or not self._game_is_over(state):
            return False
        if (
            self.PAUSE_REASON_ENGINE_ERROR not in self._pause_reasons
            and self.PAUSE_REASON_AWAITING_REMOVAL not in self._pause_reasons
        ):
            return False
        self.clear_engine_error()
        self.clear_awaiting_removal()
        self._apply_points([])
        return True

    @staticmethod
    def _guided_colors_from_state(state: Dict) -> Optional[set]:
        """Colors whose stones need placement lamps = the AI-played colors. Human moves
        need no LED (vision observing them IS the move source). None (no players_info)
        keeps the legacy guide-everything behavior.

        A remote Golaxy engine-play seat marks BOTH players_info entries "human" (the
        physical board mediates for both), so player_type alone can't see it. Task 1's
        `platform_engine_color` state field ("B"/"W"/None) names the color the remote
        engine plays; that color is guided exactly like a local player:ai would be. Read
        as a plain dict field only (no import from katrain/web/platforms — see the SBC
        build-boundary contract in CLAUDE.md)."""
        if state.get("game_type") in ("pvp_lobby", "pvp_online"):
            # Both seats are humans remotely. This box guides the opponent's
            # stones because only our seat is observed as a move.
            my_color = state.get("platform_my_color")
            if my_color in ("B", "W"):
                return {WHITE if my_color == "B" else BLACK}
        players = state.get("players_info")
        if not players:
            return None
        engine_color = state.get("platform_engine_color")
        return {
            color
            for bw, color in (("B", BLACK), ("W", WHITE))
            if (players.get(bw) or {}).get("player_type") == "player:ai" or bw == engine_color
        }

    @staticmethod
    def _setup_cells_from_state(state: Dict, board_size: int) -> set:
        """Root-setup (handicap / AB) stones: entries with no move number. Guided
        regardless of color — the '开局 N 红灯全亮' handicap flow. Same coordinate
        flip as game_state_stones_to_board (gtp_row 0 = bottom -> vision row 0 = top)."""
        cells = set()
        for entry in state.get("stones") or []:
            # [player, [col, gtp_row] | None, score_loss, move_number]
            if len(entry) >= 4 and entry[3] is None and entry[1]:
                col, gtp_row = entry[1]
                cells.add((board_size - 1 - int(gtp_row), int(col)))
        return cells

    def _apply_points(self, points: List[Dict]) -> None:
        self._apply_seq = getattr(self, "_apply_seq", 0) + 1
        if points == self._last_points:
            return
        if self._led is not None:
            if self._ranked_hint is not None:
                return
            protection = {"preserve_hint": True} if hasattr(self._led, "claim_hint") else {}
            result = (
                self._led.set_points(points, strict=False, **protection)
                if points
                else self._led.clear(strict=False, **protection)
            )
            if isinstance(result, dict) and not result.get("ok"):
                return
            self._touch()
            self._last_assert_ts = self._clock()
        self._last_points = points
        # R7.1: tell vision which intersections are lit so lamp glare on empty points
        # can't be misread as stones. The mask blocks ADDITIONS only (board_state checks
        # the last stable board): an established stone at a lit cell keeps being
        # recognized — masking it used to blind vision to the very stone a "remove" lamp
        # pointed at (lamp/recognition oscillation that made moves unregistrable) and to
        # force-clear _removal_pending while the stone was still on the board.
        if hasattr(self._vision, "set_lit_points"):
            self._vision.set_lit_points([(p["row"], p["col"]) for p in points])

    def _maybe_remind(self, plan) -> None:
        """Two escalation tiers (review B escape hatch): a gentle toast at
        reminder_after_s, then a blocking dialog at escalate_after_s offering
        retry / restored / switch-to-screen-play. Each fires once per lag episode."""
        if plan.caught_up:
            self._behind_since = None
            self._reminded = False
            self._escalated = False
            return
        now = self._clock()
        if self._behind_since is None:
            self._behind_since = now
            return
        behind_for = now - self._behind_since
        kind = None
        if not self._escalated and behind_for > self.config.escalate_after_s:
            self._escalated = True
            kind = "escalation"
        elif not self._reminded and behind_for > self.config.reminder_after_s:
            self._reminded = True
            kind = "reminder"
        if kind:
            self._manager.broadcast_to_session(
                self._session_id,
                {
                    "type": "physical_reminder",
                    "data": {
                        "kind": kind,
                        "to_place": [list(p) for p in sorted(plan.to_place)],
                        "to_remove": [list(p) for p in sorted(plan.to_remove)],
                    },
                },
            )

    # -- ranked guidance -----------------------------------------------------------

    def _ranked_hint_is_valid(self, hint: _RankedHint) -> bool:
        if hint.revoked:
            return False
        if hint.report:
            board_available = self._session_id is None and getattr(self._vision, "report_hint_board_available", True)
        else:
            board_available = hint.binding == self._session_id and self.source_is_current(hint.source)
        try:
            return bool(board_available and hint.position_is_current())
        except Exception:
            logger.warning("Failed to verify ranked hint position", exc_info=True)
            return False

    async def show_ranked_hint(
        self,
        points: List[Tuple[int, int]],
        *,
        owner: Hashable,
        position_is_current: Callable[[], bool],
        report: bool = False,
        replace_owner: Hashable | None = None,
    ) -> bool:
        """Show one ranked batch, using top-origin physical board coordinates."""
        if self._led is None or not points or len(points) > len(HINT_COLORS):
            return False
        if len(set(points)) != len(points) or any(not (0 <= r <= 18 and 0 <= c <= 18) for r, c in points):
            return False
        async with self._ranked_hint_lock:
            if not position_is_current() or self._attention_task is not None or self._pause_reasons:
                return False
            if report:
                if self._session_id is not None or not getattr(self._vision, "report_hint_board_available", True):
                    return False
            elif not self.source_is_current(self._binding_source) or not hasattr(self._vision, "begin_hint_lighting"):
                return False
            previous = self._ranked_hint
            if previous is not None:
                if self._ranked_hint_is_valid(previous) and replace_owner != previous.lighting.owner:
                    return previous.lighting.owner == owner and self._led.hint_is_current(previous.lighting)
                await self._close_ranked_hint(previous)
            if not position_is_current():
                return False
            lighting = self._led.claim_hint(owner)
            if lighting is None:
                return False
            hint = _RankedHint(
                lighting,
                position_is_current,
                report,
                self._session_id,
                self._binding_source,
                self._game_position_identity(self._latest_state),
            )
            self._ranked_hint = hint
            lamps = [{"row": r, "col": c, "color": color} for (r, c), color in zip(points, HINT_COLORS)]
            started = False
            try:
                if not report:
                    token = uuid.uuid4().hex
                    if not self._vision.begin_hint_lighting(token, points):
                        return False
                    hint.camera_token = token
                    deadline = asyncio.get_running_loop().time() + self.HINT_CAMERA_ARM_S
                    while self._ranked_hint_is_valid(hint) and self._led.hint_is_current(lighting):
                        armed, changed = self._vision.hint_lighting_status(token)
                        if changed:
                            return False
                        if armed:
                            break
                        if asyncio.get_running_loop().time() >= deadline:
                            return False
                        await asyncio.sleep(self.HINT_POLL_S)
                if not self._ranked_hint_is_valid(hint) or not self._led.hint_is_current(lighting):
                    return False
                hint.attempted_at = time.monotonic()
                result = await asyncio.to_thread(self._led.set_points, lamps, strict=True, hint=lighting)
                if (
                    not result.get("ok")
                    or result.get("shown_at") is None
                    or not self._ranked_hint_is_valid(hint)
                    or not self._led.hint_is_current(lighting)
                ):
                    return False
                if hint.camera_token:
                    self._vision.hint_lighting_shown(hint.camera_token, shown_at=result["shown_at"])
                self._touch()
                self._ranked_hint_task = asyncio.create_task(self._watch_ranked_hint(hint))
                started = True
                return True
            finally:
                if not started:
                    await self._close_ranked_hint(hint)

    def revoke_ranked_hint(self, *, owner: Hashable) -> bool:
        """Revoke this owner's pending light writes before waiting for serial I/O."""
        hint = self._ranked_hint
        if hint is None or hint.lighting.owner != owner:
            return False
        self._invalidate_ranked_hint()
        return True

    async def dismiss_ranked_hint(self, *, owner: Hashable) -> bool:
        hint = self._ranked_hint
        if not self.revoke_ranked_hint(owner=owner):
            return False
        async with self._ranked_hint_lock:
            if self._ranked_hint is hint:
                return await self._close_ranked_hint(hint)
            return hint.blackout_confirmed

    def _invalidate_ranked_hint(self) -> None:
        hint = self._ranked_hint
        if hint is not None and not hint.revoked:
            hint.revoked = True
            self._led.freeze_hint(hint.lighting)

    async def _watch_ranked_hint(self, hint: _RankedHint) -> None:
        deadline = asyncio.get_running_loop().time() + self.config.hint_timeout_s
        try:
            while self._ranked_hint is hint:
                if (
                    not self._ranked_hint_is_valid(hint)
                    or not self._led.hint_is_current(hint.lighting)
                    or asyncio.get_running_loop().time() >= deadline
                ):
                    break
                if hint.camera_token:
                    armed, changed = self._vision.hint_lighting_status(hint.camera_token)
                    if changed or not armed:
                        break
                await asyncio.sleep(self.HINT_POLL_S)
        except Exception:
            logger.warning("Failed to watch ranked hint", exc_info=True)
        finally:
            async with self._ranked_hint_lock:
                if self._ranked_hint is hint:
                    await self._close_ranked_hint(hint)

    async def _close_ranked_hint(self, hint: _RankedHint) -> bool:
        self._invalidate_ranked_hint()
        lighting = hint.lighting
        attempted_at = hint.attempted_at
        shown_at = None
        displaced = not self._led.hint_is_current(lighting)
        try:
            if attempted_at is not None:
                for _ in range(2):
                    if not self._led.hint_is_current(lighting):
                        break
                    result = await asyncio.to_thread(self._led.clear, strict=True, hint=lighting)
                    if result.get("ok") and self._led.hint_is_current(lighting):
                        shown_at = result.get("shown_at")
                        if shown_at is not None:
                            break
                if shown_at is None:
                    # A different display may be finishing its takeover. If its
                    # blackout cannot be proven now, the camera keeps the fence.
                    deadline = asyncio.get_running_loop().time() + self.HINT_TAKEOVER_ACK_S
                    while True:
                        shown_at = self._led.hint_recovery_blackout_at(
                            attempted_at=attempted_at, connection_generation=lighting.connection_generation
                        )
                        if shown_at is not None or asyncio.get_running_loop().time() >= deadline:
                            break
                        if not self._led.reference_lighting_snapshot().available:
                            break
                        await asyncio.sleep(self.HINT_POLL_S)
        finally:
            hint.blackout_confirmed = shown_at is not None or attempted_at is None
            try:
                if hint.camera_token:
                    if hint.blackout_confirmed:
                        # When no light write was attempted the armed mask itself
                        # is the only camera state to retire.
                        self._vision.finish_hint_lighting(
                            hint.camera_token, shown_at=time.monotonic() if shown_at is None else shown_at, dark=True
                        )
                    else:
                        self._vision.defer_hint_blackout(
                            hint.camera_token,
                            attempted_at=attempted_at,
                            connection_generation=lighting.connection_generation,
                        )
            finally:
                self._led.release_hint(lighting, blackout_verified=hint.blackout_confirmed)
                self._ranked_hint = None
                if not displaced:
                    self._last_points = None
                    self._wake()
        return hint.blackout_confirmed

    # -- hint (Task 8 wires the endpoint) ----------------------------------------

    # Top-3 AI hint candidate LED colors (synchronized with digital board & HintPanel):
    # 1st choice (首选): Red, 2nd choice (次选): Yellow, 3rd choice (三选): Green.
    HINT_CANDIDATE_RGBS: Tuple[Tuple[int, int, int], ...] = (
        (255, 48, 48),
        (255, 200, 0),
        (40, 220, 100),
    )

    def show_hint(self, points: List[Tuple[int, int]]) -> None:
        """Blink Red/Yellow/Green lamps on the top-N points (1st=Red, 2nd=Yellow,
        3rd=Green; fallback white). Suspends reconciliation AND move detection while
        lit; board motion dismisses the lamps so a hinted stone can be recognized
        normally, without waiting for the timeout."""
        if self._ranked_hint is not None:
            return
        self.dismiss_attention()
        self.dismiss_hint()
        logger.info("hint started: %d candidates, timeout=%.1fs", len(points), self.config.hint_timeout_s)
        self._add_pause_reason(self.PAUSE_REASON_HINT)
        if hasattr(self._vision, "set_lit_points"):
            self._vision.set_lit_points(list(points))
        self._hint_task = asyncio.get_running_loop().create_task(
            self._blink(points, self._clock(), rgb=(255, 255, 255), timeout_s=self.config.hint_timeout_s, kind="hint")
        )

    def dismiss_hint(self) -> None:
        had_hint = self._hint_task is not None or self.PAUSE_REASON_HINT in self._pause_reasons
        if self._hint_task is not None and not self._hint_task.done():
            self._hint_task.cancel()
        self._hint_task = None
        self._end_hint()
        if had_hint:
            self._wake()

    def _end_hint(self) -> None:
        if self.PAUSE_REASON_HINT not in self._pause_reasons:
            return
        # Blank lamps and release their mask BEFORE resuming detection. The normal
        # tick may still be suspended by an engine error, so it cannot own cleanup.
        self._last_points = None
        self._apply_points([])
        self._remove_pause_reason(self.PAUSE_REASON_HINT)  # stays paused if another reason remains
        self._last_points = None  # force the game lamp state to re-send next tick
        self._wake()

    def show_attention(self, points: List[Tuple[int, int]], source: str) -> None:
        """Brief violet blink at vision-grid points without blocking recognition.

        An unchanged issue is shown once until its source reports resolution. This
        prevents repeated worker mismatch events from making the blink perpetual.
        """
        normalized = tuple(sorted({(int(r), int(c)) for r, c in points if 0 <= r <= 18 and 0 <= c <= 18}))
        # Vision emits the same anomaly every few stable frames; one flash per
        # unresolved episode is enough. A judge request is a deliberate new tap,
        # so show its points again even when the verdict is unchanged.
        if not normalized or (source == "vision" and self._attention_seen.get(source) == normalized):
            return
        self._invalidate_ranked_hint()
        self.dismiss_attention()
        self.dismiss_hint()
        self._attention_seen[source] = normalized
        self._attention_source = source
        self._attention_restore_points = list(self._last_points or [])
        if hasattr(self._vision, "set_lit_points"):
            try:
                self._vision.set_lit_points(list(normalized), mask_points=[])
            except TypeError:
                self._vision.set_lit_points(list(normalized))
        self._attention_task = asyncio.get_running_loop().create_task(
            self._blink(
                list(normalized),
                self._clock(),
                rgb=(160, 64, 255),
                timeout_s=self.config.attention_timeout_s,
                kind="attention",
            )
        )

    def clear_attention(self, source: str) -> None:
        """Mark a mismatch source resolved, allowing a later identical issue to flash."""
        self._attention_seen.pop(source, None)
        if self._attention_source == source:
            self.dismiss_attention()

    def dismiss_attention(self) -> None:
        had_attention = self._attention_task is not None or self._attention_source is not None
        if self._attention_task is not None and not self._attention_task.done():
            self._attention_task.cancel()
        self._attention_task = None
        self._end_attention()
        if had_attention:
            self._wake()

    def _end_attention(self) -> None:
        if self._attention_source is None:
            return
        self._attention_source = None
        restore = self._attention_restore_points
        self._attention_restore_points = []
        # Reset cached LED state so subsequent tick replaces violet directly, falling
        # back to an explicit clear only if the tick had nothing to apply.
        self._last_points = None
        if self._session_id is None:
            self._apply_points([])
            return
        before_seq = getattr(self, "_apply_seq", 0)
        if self.PAUSE_REASON_AWAITING_REMOVAL in self._pause_reasons:
            self._tick_awaiting_removal()
            if getattr(self, "_apply_seq", 0) == before_seq:
                self._apply_points([])
        elif not self._suspended:
            self._tick_once()
            if getattr(self, "_apply_seq", 0) == before_seq:
                self._apply_points([])
        elif restore and self.PAUSE_REASON_GAME_OVER not in self._pause_reasons:
            self._apply_points(restore)
        else:
            self._apply_points([])
        self._wake()

    async def _blink(
        self,
        points: List[Tuple[int, int]],
        started_at: float,
        *,
        rgb: Tuple[int, int, int],
        timeout_s: float,
        kind: str,
    ) -> None:
        half = self.config.hint_blink_period_s / 2
        deadline = started_at + timeout_s
        on = True
        try:
            while self._clock() < deadline:
                # Motion filtering runs even while MoveDetector is paused. A hand
                # entering the board ends the light/mask before stone confirmation;
                # old motion from before this hint cannot dismiss it.
                last_motion_at = getattr(self._vision, "last_motion_at", None)
                if last_motion_at is not None and last_motion_at > started_at:
                    logger.info("%s dismissed on board motion", kind)
                    break
                if self._led is not None:
                    if on:
                        if kind == "hint":
                            point_rgbs = [
                                self.HINT_CANDIDATE_RGBS[i] if i < len(self.HINT_CANDIDATE_RGBS) else rgb
                                for i in range(len(points))
                            ]
                        else:
                            point_rgbs = [rgb] * len(points)
                        self._led.set_rgb_points(
                            [{"row": r, "col": c, "rgb": pt_rgb} for (r, c), pt_rgb in zip(points, point_rgbs)],
                            strict=False,
                        )
                    else:
                        self._led.clear(strict=False)
                    self._touch()
                on = not on
                await asyncio.sleep(half)
        except asyncio.CancelledError:
            raise
        finally:
            # A cancelled previous blink must not clear its replacement.
            if kind == "hint" and self._hint_task is asyncio.current_task():
                self._hint_task = None
                self._end_hint()
            elif kind == "attention" and self._attention_task is asyncio.current_task():
                self._attention_task = None
                self._end_attention()
