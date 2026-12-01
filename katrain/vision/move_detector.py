"""
Detects newly placed stones by comparing consecutive board states.

Only detects "new stone added" — automatically handles captures (removed opponent stones
are ignored). Provides force_sync() for undo/endgame scenarios.
"""

import numpy as np

from katrain.vision.board_state import EMPTY

# --- per-cell reputation -----------------------------------------------------
# Measured on RK3562 2026-09-20: vision (18,13) produced 69 candidate flashes across
# 3 processes (405 seconds lit) and was auto-confirmed twice at 0.50-0.57 confidence,
# while the device's global add gate was 0.40 and its ambiguous gate 0.42. Raising
# those globals would have blocked it — and would equally have blocked the genuinely
# weak stones the low gates exist for (one real stone never entered its game all day).
# So the extra bar is charged per intersection, to the ones that have actually lied.
# Only ONE signal is charged: a candidate that appeared and then ran out of miss grace
# without confirming. A "confirmed twice in a short window" signal was deliberately NOT
# added — the caller-owned-baseline contract makes an unactioned confirmation re-fire on
# purpose, so penalising repeats would condemn a legitimate weak stone that is waiting on
# the user's confirmation card.
#
# Fix round 1: a suspect cell's EXTRA BAR IS THE AMBIGUOUS ROUTING GATE ONLY (applied by
# the workers via SUSPECT_CONFIDENCE_BONUS) — never the confirmation frame count. An
# earlier version doubled required_frames here for a suspect cell; that was wrong,
# because "abandonment is what a real stone never does" is false — the class docstring's
# own miss_grace paragraph says a marginal-confidence stone blinks out for a frame or
# two, so a weak real stone oscillating near the keep gate produces exactly the abandon
# signature this module charges, which is the measured profile of that day's own F2
# casualties (a real stone that never entered its game). Worse, the frame count gates
# detect_new_move's return value, which sits upstream of BOTH auto-play and the
# ambiguous card (the promoter only runs when no candidate is pending at all) — so a
# suspect cell that could never assemble the doubled count confirmed nowhere, ever: the
# silent, permanent loss the fix was meant to prevent, manufactured by the fix itself.
# The routing gate alone is sufficient against the measured event: real confirmed moves
# on this box peak at p25=0.72 (config_service.py), the (18,13) phantom auto-confirmed
# at 0.50 and 0.57 (already its peak values), and 0.42 + 0.25 = 0.67 sits strictly
# between the two — so the phantom is routed to the card deterministically, and the
# large majority of real moves still clear the routing gate and auto-play; a real move
# too weak to clear it still reaches the user via the card, never vanishes. Accrual
# (~1 point per abandon cycle, every >= miss_grace + 2 frames) outruns decay (1 point
# per 300 frames) for a cell that keeps producing candidates, so such a cell stays
# suspect indefinitely — that is now fine, because the only cost of staying suspect is
# a confirmation tap, never a lost move.
#
# Fix round 1 (review Finding 5) — when the abandon signal is charged, corrected. The
# round-0 brief said this penalty moved into the aging loop "charged on exactly the same
# event". It is the same event DELAYED: the pre-L1 code charged the pending cell the
# instant a diff at a DIFFERENT single cell displaced it, whereas the aging loop charges
# it only after miss_grace + 1 consecutive absent frames — 3 frames on the device
# (miss_grace=2), about 1.3 s at the measured 2.3 fps.
#
# That delay is NOT a uniform weakening, and fix round 2 corrects this comment for saying
# so: it depends entirely on the regime. Measured at consistency_frames=5, miss_grace=2
# over 120 frames, points accrued on the flagged cell, 2545a061 -> HEAD:
#   * two cells alternating one per frame — the only shape the old displacement charge
#     could fire in at all, since it required len(diff) == 1:  60 -> 0   WEAKER
#   * one cell flickering alone, lit 1 frame / dark 3:         30 -> 30  IDENTICAL
#   * that same flicker with a second cell also changing:       0 -> 30  STRONGER
# The third line is L1's doing and it is the regime that matters: the old
# `len(diff_positions) > 1` hard reset DELETED the candidate without charging it, so
# pre-L1 L2 was not merely slower under board churn, it was completely inert — which is
# exactly where a persistent phantom lives. The first line is accepted: the displacement
# charge existed only because a single shared candidate slot let one cell destroy another
# (the starvation bug L1 removes), and it fell on whichever cell LOST that slot — a real
# stone displaced by a phantom flashing beside it was charged exactly as readily as the
# phantom, which is F2's shape, not F1's.
SUSPICION_ABANDON = 1  # became a candidate, then vanished without confirming
SUSPICION_CARDED = 1  # confirmed, but too weak for the caller to play without asking
SUSPICION_THRESHOLD = 3  # at or above this, the cell is suspect
SUSPICION_DECAY_FRAMES = 300  # every N frames every cell loses a point
SUSPECT_CONFIDENCE_BONUS = 0.25  # extra the ambiguous gate demands from a suspect cell (workers only)

# Simultaneous diffs at or above this count are scene disruption (a hand sweeping
# across the board, the board being moved), not "a phantom next to a real stone".
# Below it, every changed cell is simply its own candidate. The old rule was
# `> 1` — which made the WHOLE BOARD the criterion for whether YOUR move counts,
# and on RK3562 2026-09-20 one persistent edge phantom kept a real stone from ever
# entering its game.
DISRUPTION_THRESHOLD = 4

# Maximum consecutive frames an unvoted raw candidate of the expected color can
# veto confirmation of a single voted candidate before expiring if it never enters
# the voted board.
UNVOTED_VETO_MAX_FRAMES = 2


class MoveDetector:
    """Detects new moves by comparing board states across frames.

    ``miss_grace``: a marginal-confidence stone can blink out of the observed board for
    a frame or two (a confidence dip or a cell-rounding wobble absorbed by voting); a
    zero-tolerance counter would reset on every blink and NEVER accumulate
    ``consistency_frames``, leaving the stone permanently unconfirmable. A pending move
    therefore survives up to ``miss_grace`` consecutive absent frames with its count
    frozen; only a longer absence (stone actually removed / noise gone) abandons it.
    Changes at or above ``disruption_threshold`` cells in one frame still hard-reset —
    that is scene disruption, not flicker. Below it every changed cell is its own
    candidate with its own streak, so a phantom elsewhere on the board can no longer
    starve a real move (RK3562 2026-09-20: it starved one for an entire game).

    THE CALLER OWNS THE BASELINE: ``detect_new_move`` does NOT advance ``prev_board``
    when it confirms — call ``force_sync()`` once the move has actually been accepted
    downstream. Advancing at confirm time silenced detection permanently whenever the
    confirmed move was then diverted (low-confidence prompt the user never answered,
    out-of-turn rejection, gateway rejection): the baseline already contained the
    stone, no game update ever arrived to re-sync it, and no move could fire again.
    An unactioned confirm therefore re-fires every ``consistency_frames`` frames;
    callers gate re-emission (cooldowns) rather than losing the move forever.
    """

    def __init__(
        self, consistency_frames: int = 3, miss_grace: int = 2, disruption_threshold: int = DISRUPTION_THRESHOLD
    ):
        self.consistency_frames = consistency_frames
        self.miss_grace = miss_grace
        self.disruption_threshold = disruption_threshold
        self.prev_board: np.ndarray | None = None
        # (row, col, color) -> {"count": int, "misses": int, "first_seen": int}
        self._candidates: dict[tuple[int, int, int], dict[str, int]] = {}
        self._suspicion: dict[tuple[int, int], int] = {}
        self._frame_index = 0
        self._conflict_candidates: tuple[tuple[int, int, int], ...] = ()
        self._in_conflict: bool = False
        self._conflict_frames: int = 0
        self._unvoted_veto_streak: int = 0

    def _leader(self, expected_color: int | None = None) -> tuple[int, int, int] | None:
        """Candidate closest to confirming: longest streak, oldest first-seen breaks ties."""
        candidates = (
            self._candidates if expected_color is None else [k for k in self._candidates if k[2] == expected_color]
        )
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda k: (-self._candidates[k]["count"], self._candidates[k]["first_seen"]),
        )

    def leader_for(self, expected_color: int | None = None) -> tuple[int, int, int] | None:
        """Return the leading candidate, optionally scoped to ``expected_color``."""
        return self._leader(expected_color)

    def count_for(self, expected_color: int | None = None) -> int:
        """Consecutive sightings of the leading candidate for ``expected_color``."""
        leader = self._leader(expected_color)
        return 0 if leader is None else self._candidates[leader]["count"]

    def about_to_confirm_for(self, expected_color: int | None = None) -> bool:
        """Color-scoped ``about_to_confirm`` check."""
        return self.count_for(expected_color) == self.consistency_frames - 1

    @property
    def conflict_candidates(self) -> tuple[tuple[int, int, int], ...]:
        """Sorted competing same-color candidates once conflict persists for consistency_frames."""
        return self._conflict_candidates

    @property
    def in_conflict(self) -> bool:
        """True while same-color competition or an active unvoted veto is blocking confirmation."""
        return self._in_conflict

    def _reset_conflict_state(self) -> None:
        self._in_conflict = False
        self._conflict_frames = 0
        self._conflict_candidates = ()
        self._unvoted_veto_streak = 0

    def clear_candidates(self) -> None:
        """Clear candidate streaks and conflict state without clearing cell suspicion."""
        self._candidates.clear()
        self._reset_conflict_state()

    @property
    def pending_move(self) -> tuple[int, int, int] | None:
        """The leading candidate. Read by both workers every frame (confidence-peak
        tracking and the "confirming" chip). Read-only on purpose: there is now more
        than one candidate, so any assignment site would be a bug."""
        return self._leader()

    @property
    def count(self) -> int:
        """Consecutive sightings of the leading candidate."""
        leader = self._leader()
        return 0 if leader is None else self._candidates[leader]["count"]

    @property
    def about_to_confirm(self) -> bool:
        """True on the frame whose successor can confirm the leading candidate — on the
        SLOW path only. It is false for the whole of a fast-path confirmation.

        Say that plainly, because it is the majority regime and an earlier wording of
        this docstring did not: the predicate is ``count == consistency_frames - 1``, but
        the workers hand ``detect_new_move`` a smaller ``required_frames`` for a candidate
        whose confidence peak clears the fast bar, and such a candidate is confirmed and
        deleted at ``required_frames``. At the device constants (consistency_frames 5,
        move_confirm_fast_frames 3) a fast candidate is seen at counts 1, 2, 3 and never
        reaches 4, so this never fires for it — and the workers' own measurement is that
        80% of real moves on a 117-move game take that path.

        The consequence is that the software-AE mute this predicate implements is OFF for
        those moves. That is accepted, not overlooked (final review F-4). MoveDetector
        cannot see the per-call fast decision — it is the caller's, made from a confidence
        reading this class never receives — so making the predicate exact would mean
        threading the workers' per-frame fast flag back into the detector. What that would
        buy is bounded on both sides:
          * AE actuation is already rare. An exposure step needs the median out of band in
            the SAME direction for 2 evaluations spaced 2.0s apart, and is followed by a
            2.0s hold-off (auto_exposure.py defaults) — it cannot land on frame after
            frame of a 3-frame window.
          * If one does land there, the worst case is a lost sighting, and ``miss_grace``
            (2 on the device) freezes the streak rather than dropping it, so the cost is
            latency, not a lost move.
          * It cannot turn a card into an auto-play: that routing gate compares the WINDOW
            PEAK (PendingConfidencePeak), not the confirm-frame value, so a darker frame
            at the end of a window cannot raise the number the gate reads.
        The mute that mattered was the unbounded one this replaced (``pending_move is not
        None``), which after L1 latched permanently and closed the promoter — see below.

        This replaces ``pending_move is not None`` at the two worker sites that used it
        as a MUTE (the stuck-stone promoter, and software AE actuation). Since L1,
        every changed cell is its own candidate, so ``pending_move is not None`` goes
        true the moment ANY cell lights up anywhere on the board and — with two cells
        lit at once — effectively never goes false again: over 200 modelled frames with
        two persistently-lit sub-gate cells (the 2026-09-20 shape: phantom (18,13) plus
        R18 (1,16) stuck 71 s) it was open 1/200 frames, against 199/200 before L1. A
        permanent mute on the promoter removes the only route a sub-add real stone has
        to the user, which is the measured F2 casualty this plan exists to fix.

        The leader's COUNT is bounded where its existence is not: a candidate confirms
        and is deleted at consistency_frames, so ``count`` cycles instead of latching.
        Open-rate with this predicate, same 200-frame runs: no phantom 87% (unchanged),
        one permanent phantom 80%, two persistent staggered 60%, two persistent in a D6
        exact tie 100%, three persistent staggered 41% — never near zero.
        """
        return self.count == self.consistency_frames - 1

    def _penalize(self, cell: tuple[int, int], points: int) -> None:
        self._suspicion[cell] = self._suspicion.get(cell, 0) + points

    def _decay_suspicion(self) -> None:
        """Every cell loses one point, every SUSPICION_DECAY_FRAMES frames.

        Frames, not wall-clock: what is being decayed is "how many chances has this
        cell had to lie", which is counted in observations. (Contrast the missing-stone
        hold in SyncStateMachine, which measures real elapsed occlusion and therefore
        must use wall-clock.)
        """
        for cell in list(self._suspicion):
            if self._suspicion[cell] <= 1:
                del self._suspicion[cell]
            else:
                self._suspicion[cell] -= 1

    def charge_carded_confirmation(self, row: int, col: int) -> None:
        """Charge a cell whose confirmation the caller would not auto-play.

        SUSPICION_ABANDON is charged only in the aging loop, so a cell that keeps
        REACHING consistency_frames is charged nothing however often it lies — L2's
        one signal is absent from exactly the profile that injects. Modelled on the
        2026-09-20 device profile (5 confirm frames, miss_grace 2, ~2.3 fps, the
        (18,13) phantom at 13 lit / 13 dark frames), adding this signal moved the cell
        across SUSPICION_THRESHOLD at frame 16 instead of frame 68, and under heavy
        board churn at frame 16 instead of frame 120.

        D4 vetoed charging repeat confirmations; that veto still holds for the
        AUTO-PLAYED ones and this method must never be called on that branch. Charging
        the CARDED ones is free for a real stone by construction: is_suspect() has
        exactly two consumers (the two workers' ambiguous routing gate), its only
        effect is a constant SUSPECT_CONFIDENCE_BONUS on that gate, and that gate's
        else-branch is the card. A cell charged here was ALREADY being carded, so the
        charge cannot change where its stone goes — only whether a later, stronger
        sighting at the same cell auto-plays or asks. Measured over 400-frame games:
        with real peaks in the device's measured 0.55-0.80 band no cell is ever
        charged at all; with every real peak forced below the 0.42 gate, two cells do
        cross the threshold and the number of stones that reach the user is identical
        with and without this signal.
        """
        self._penalize((row, col), SUSPICION_CARDED)

    def suspicion_of(self, row: int, col: int) -> int:
        """Accumulated evidence that this intersection produces candidates that are not moves."""
        return self._suspicion.get((row, col), 0)

    def is_suspect(self, row: int, col: int) -> bool:
        return self.suspicion_of(row, col) >= SUSPICION_THRESHOLD

    def reset_suspicion(self) -> None:
        """Clear all reputation state — session UNBIND only.

        Deliberately NOT called from force_sync: force_sync runs on every
        expected-board push (several times a second while the engine streams), so
        clearing there would mean the counter could never accumulate.
        """
        self._suspicion.clear()

    def _resolve_turn_conflict(
        self,
        expected_color: int,
        active_current: set[tuple[int, int, int]],
        ignore_cells: set | None,
        unvoted_veto_cells: set[tuple[int, int, int]] | None,
    ) -> bool:
        """Enforce same-color turn competition and unvoted raw veto.

        Returns True when confirmation must pause on this frame.
        """
        same_color_active = {k for k in self._candidates if k[2] == expected_color}
        same_color_present = same_color_active & active_current
        if len(same_color_active) >= 2:
            self._in_conflict = True
            self._unvoted_veto_streak = 0
            if len(same_color_present) >= 2:
                self._conflict_frames += 1
                if self._conflict_frames >= self.consistency_frames:
                    self._conflict_candidates = tuple(sorted(same_color_present))
            return True

        if len(same_color_active) == 1:
            has_unvoted_veto = bool(
                unvoted_veto_cells
                and any(
                    clr == expected_color
                    and (r, c, clr) not in same_color_active
                    and (not ignore_cells or (r, c) not in ignore_cells)
                    for (r, c, clr) in unvoted_veto_cells
                )
            )
            if has_unvoted_veto:
                self._unvoted_veto_streak += 1
                if self._unvoted_veto_streak <= UNVOTED_VETO_MAX_FRAMES:
                    self._in_conflict = True
                    return True
                if self._conflict_frames == 0:
                    self._in_conflict = False
                    self._conflict_candidates = ()
                    return False

            if self._in_conflict:
                if self._conflict_frames == 0:
                    self._reset_conflict_state()
                    return False
                surviving = next(iter(same_color_active))
                if surviving in active_current:
                    self._candidates[surviving] = {"count": 1, "misses": 0, "first_seen": self._frame_index}
                else:
                    self._candidates[surviving]["count"] = 0
                    self._candidates[surviving]["first_seen"] = self._frame_index
                self._reset_conflict_state()
                return True

            self._unvoted_veto_streak = 0
            return False

        self._reset_conflict_state()
        return False

    def detect_new_move(
        self,
        board: np.ndarray,
        ignore_cells: set | None = None,
        *,
        required_frames: int | None = None,
        expected_color: int | None = None,
        unvoted_veto_cells: set[tuple[int, int, int]] | None = None,
        spill_cells: set[tuple[int, int]] | None = None,
    ) -> tuple[int, int, int] | None:
        """
        Compare current board with previous accepted state.

        ``required_frames``: how many sightings confirm THIS move, overriding
        ``consistency_frames`` for this call only. The caller passes a smaller number
        when it can already see the stone clearly (see the confidence-adaptive gate in
        the workers). None — including "the caller has no confidence reading yet" —
        keeps the full ``consistency_frames``: an unknown stone is a weak stone, and the
        slow path is the safe one. The value is read fresh on every frame rather than
        stored, so a candidate whose confidence decays mid-window is held to the longer
        count instead of being confirmed on the strength of one good early frame.

        ``ignore_cells``: (row, col) intersections that can never be a new move — the
        frame's removal-lit ∩ expected-empty mask. A stone physically sitting on a
        just-captured / removal-lit point is a leftover the system is asking the user to
        REMOVE, not a placement; treating it as an addition re-injects a phantom move onto
        the captured point. The mask is re-derived every frame, so it protects durably even
        after the streaming SET_EXPECTED_BOARD force-syncs ``prev_board`` back to the bare
        digital board (which would otherwise resurrect the leftover as an EMPTY→stone diff).

        ``expected_color``: when provided, restricts confirmation and same-color competition
        tracking to stones matching ``expected_color``. Multiple competing candidates of
        ``expected_color`` block confirmation until convergence, then force a fresh recount.

        ``unvoted_veto_cells``: raw unvoted ``(row, col, color)`` cells that can briefly veto
        a single candidate's premature confirmation for up to ``UNVOTED_VETO_MAX_FRAMES``.

        ``spill_cells``: ``(row, col)`` cells that must not use the ``required_frames`` fast
        shortcut and always require full ``consistency_frames``.

        Returns:
            (row, col, color) if a single new stone is confirmed, None otherwise.
            Only detects stones added to empty positions (captures are ignored).
        """
        self._frame_index += 1
        if self._frame_index % SUSPICION_DECAY_FRAMES == 0:
            self._decay_suspicion()

        if self.prev_board is None:
            self.prev_board = board.copy()
            return None

        # Find positions where a stone was added to a previously empty intersection
        diff_positions = []
        for r in range(board.shape[0]):
            for c in range(board.shape[1]):
                if ignore_cells and (r, c) in ignore_cells:
                    continue
                if self.prev_board[r][c] == EMPTY and board[r][c] != EMPTY:
                    diff_positions.append((r, c, int(board[r][c])))

        if len(diff_positions) >= self.disruption_threshold:
            # Scene disruption: abandon everything, and charge nobody — this is not
            # any one cell's fault.
            self.clear_candidates()
            return None

        # `required_frames` is evidence about ONE stone: the caller measured the
        # confidence peak of whichever cell was leading when it called (the workers read
        # peak_for(pending_move) immediately before this call). Capture that cell BEFORE
        # the candidate update, and let only it use the shortcut — otherwise a confident
        # real stone hands its 3-frame fast path to a weak phantom sharing the frame, and
        # the phantom auto-plays two frames early.
        #
        # Note (fix round 1): this restriction is kept as a cheap invariant, not as a
        # tested branch. Before the suspect frame-count multiplier was removed, a suspect
        # leader could need MORE sightings than the shortcut granted, so a non-leader
        # candidate confirming on the leader's shortcut was an observable leak
        # (test_the_fast_path_is_not_lent_to_another_candidate, dropped in fix round 1).
        # Without the multiplier, `fast_cell` is captured once per call as whichever key
        # already has the highest count (ties broken by first_seen) BEFORE this frame's
        # counts are bumped, and `ready` is later sorted the same way — so a non-leader
        # key can never reach a count that lets it overtake the leader within the same
        # call, whether or not it were (wrongly) granted the shortcut. The restriction
        # still guards against a future change to that ordering; it just has no scenario
        # left in this file that can distinguish "restriction present" from "restriction
        # removed".
        #
        # Controller amendment (2026-09-21): the paragraph above is only half the story.
        # `ready` is built from `current` (this frame's diffs) but `fast_cell` is taken
        # from ALL candidates, including ones absent this frame but still inside
        # miss_grace. So a miss-graced leader that is absent THIS frame is not in
        # `ready` at all, leaving a second candidate alone in it — eligible for a
        # fast-path allowance that was measured on a different stone entirely. See
        # test_fast_path_not_lent_to_a_miss_graced_leaders_neighbor, which reproduces
        # this with the plain constants (no suspicion involved).
        fast_cell = self._leader(expected_color)

        current = {(r, c, clr) for r, c, clr in diff_positions}
        active_current = current if expected_color is None else {k for k in current if k[2] == expected_color}

        # Age out candidates that are not visible this frame. A marginal stone blinks,
        # so a short absence only freezes the streak (miss_grace); a longer one
        # abandons the candidate and charges that cell a point of suspicion.
        for key in list(self._candidates):
            if key in active_current:
                continue
            cand = self._candidates[key]
            cand["misses"] += 1
            if cand["misses"] > self.miss_grace:
                self._penalize((key[0], key[1]), SUSPICION_ABANDON)
                del self._candidates[key]

        for key in active_current:
            cand = self._candidates.get(key)
            if cand is None:
                self._candidates[key] = {"count": 1, "misses": 0, "first_seen": self._frame_index}
            else:
                cand["count"] += 1
                cand["misses"] = 0

        if expected_color is None:
            self._reset_conflict_state()
        elif self._resolve_turn_conflict(expected_color, active_current, ignore_cells, unvoted_veto_cells):
            return None

        if not active_current:
            return None

        fast_needed = self.consistency_frames if required_frames is None else max(1, int(required_frames))
        ready = []
        for key in active_current:
            # Fix round 1 (Task 3) removed the suspect frame-count multiplier: it gated
            # detect_new_move's return, which sits upstream of BOTH auto-play and the
            # ambiguous card, so a suspect cell that could not assemble enough sightings
            # confirmed nowhere at all — silent loss, the worst F2 outcome, manufactured
            # by the F1 fix. A suspect cell now confirms on the same count as an honest
            # one; only the workers' post-confirmation ambiguous-routing gate (raised by
            # SUSPECT_CONFIDENCE_BONUS) decides auto-play vs. card. Do not reintroduce an
            # `is_suspect` check here.
            is_spilled = spill_cells is not None and (key[0], key[1]) in spill_cells
            needed = fast_needed if (key == fast_cell and not is_spilled) else self.consistency_frames
            if self._candidates[key]["count"] >= needed:
                ready.append(key)
        if not ready:
            return None

        ready.sort(key=lambda k: (-self._candidates[k]["count"], self._candidates[k]["first_seen"]))
        move = ready[0]
        # D6: two stones that appeared on the SAME frame and advanced in lockstep is
        # genuine ambiguity, not a phantom beside a real stone. Emit nothing.
        #
        # Fix round 1 (review Finding 2) moved this off `ready`. The old form compared
        # ready[0] against ready[1] only, and was bypassed outright whenever the fast
        # path was active: only `fast_cell` clears `fast_needed`, so the tied cell never
        # entered `ready`, `len(ready) == 1`, and the block did not run. Measured with
        # consistency_frames=5, miss_grace=2, required_frames=3, two cells lit on the
        # same frame in lockstep: [None, None, (18,13,W), (2,10,W)] — BOTH confirmed,
        # one frame apart, the winner decided by set-iteration order inside _leader()'s
        # min(). Finding 7: that form also had an unstated dependency, that `ready.sort`
        # is a STABLE sort on the same key, so exactly-tied entries are adjacent and
        # comparing the top two covered 3+ candidates; changing the sort would have
        # broken D6 silently.
        #
        # What this loop depends on instead: `ready` is built from `current`, so `move`
        # is in `current`; and the tie is searched over `current` — the cells actually
        # advancing THIS frame — never over `self._candidates`. That is deliberate, not
        # incidental. A miss-graced candidate is absent this frame and so is by
        # definition not advancing in lockstep with anyone; blocking the leader on its
        # account would silently lose a real move, which is F2 and strictly worse than
        # the ambiguity this rule guards against.
        lead = self._candidates[move]
        for key in active_current:
            if key == move:
                continue
            cand = self._candidates[key]
            if cand["count"] == lead["count"] and cand["first_seen"] == lead["first_seen"]:
                return None

        # Baseline deliberately NOT advanced (see class docstring): the caller
        # force_syncs once the move is actually accepted downstream.
        del self._candidates[move]
        self._reset_conflict_state()
        return move

    def force_sync(self, board: np.ndarray) -> None:
        """Force-update the reference board (for undo, endgame cleanup, manual reset).

        Clears candidates but NOT reputation — force_sync runs on every expected-board
        push, so clearing reputation here would mean it never accumulates. Use
        reset_suspicion() for that.
        """
        self.prev_board = board.copy()
        self.clear_candidates()


class PendingConfidencePeak:
    """Peak cell-confidence of the current pending move across its confirmation window.

    A marginal stone's per-frame confidence oscillates around the ambiguous gate
    (far-side stones on the Mac rig confirm at 0.32-0.53 instantaneous), so gating
    card-vs-autoplay on the single confirm-frame value is a coin flip. The peak over
    the whole multi-frame window is the best view the detector ever had of the stone
    and is far more stable — gate on that instead.

    Scoped to ONE window: the peak resets whenever the pending cell changes or clears,
    so state never goes stale across moves. Cross-cell leaks are impossible — a confirm
    requires the same cell pending for the entire window, and ``gate_confidence`` only
    applies the peak to that cell. An unbacked (spill-assigned) cell never appears in
    conf_map, so its peak stays 0.0 and it still routes to the ambiguous dialog.
    """

    def __init__(self) -> None:
        self._key: tuple[int, int] | tuple[int, int, int] | None = None
        self._peak: float = 0.0

    @staticmethod
    def _normalize_key(pending: tuple | None) -> tuple[int, int] | tuple[int, int, int] | None:
        if pending is None:
            return None
        if len(pending) >= 3:
            return (int(pending[0]), int(pending[1]), int(pending[2]))
        return (int(pending[0]), int(pending[1]))

    def observe(self, pending: tuple[int, int, int] | tuple[int, int] | None, conf_map: dict) -> None:
        """Feed one frame: the current pending move (before detect_new_move) + cell confidences."""
        key = self._normalize_key(pending)
        if key is None:
            self._key = None
            self._peak = 0.0
            return
        if key != self._key:
            self._key = key
            self._peak = 0.0
        if len(key) == 3:
            conf = conf_map.get(key)
            if conf is None:
                conf = conf_map.get((key[0], key[1]), 0.0)
        else:
            conf = conf_map.get(key, 0.0)
        if conf > self._peak:
            self._peak = conf

    def gate_confidence(self, row: int, col: int, instant_conf: float, color: int | None = None) -> float:
        """Confidence to compare against the ambiguous gate: max(instant, window peak)."""
        if self._key is None:
            return instant_conf
        if color is not None and len(self._key) == 3:
            matches = self._key == (row, col, color)
        else:
            matches = (self._key[0], self._key[1]) == (row, col)
        if matches:
            return max(instant_conf, self._peak)
        return instant_conf

    def peak_for(self, pending: tuple[int, int, int] | tuple[int, int] | None) -> float | None:
        """Window peak for ``pending``, or None when this window is about someone else.

        None means "no reading", which callers must treat as "not confident" rather than
        as a zero — the confidence-adaptive confirmation gate relies on that distinction
        to keep an unmeasured stone on the slow path.
        """
        key = self._normalize_key(pending)
        if key is None or self._key is None:
            return None
        if len(key) == 3 and len(self._key) == 3:
            matches = key == self._key
        else:
            matches = (key[0], key[1]) == (self._key[0], self._key[1])
        return self._peak if matches else None


class AmbiguousPromoter:
    """Promotes a persistently sub-add-confidence stone to a user confirmation prompt.

    Confidence hysteresis gives a real stone that never crosses the ADD threshold no
    path onto the board: keep-tier detections may only sustain existing stones. A real
    stone persists frame after frame, while glare/noise flickers — so a cell whose
    sub-add detection survives ``promote_frames`` CONSECUTIVE frames is worth asking
    the user about (ambiguous_stone -> AmbiguousMoveCard -> confirm plays the move).

    ``step()`` is fed the per-frame candidate cells (already filtered by the worker to
    sub-add confidence, empty in the stable and expected boards, unmasked). It returns
    at most one ``(row, col, class_id, confidence)`` per call; an emitted cell enters a
    ``cooldown_frames`` cooldown so a declined prompt doesn't immediately re-fire.

    ``miss_grace``: like MoveDetector, a marginal stone blinks — a cell absent for up to
    this many consecutive frames keeps its streak frozen instead of restarting from 0.
    """

    def __init__(self, promote_frames: int = 12, cooldown_frames: int = 120, miss_grace: int = 2):
        self.promote_frames = promote_frames
        self.cooldown_frames = cooldown_frames
        self.miss_grace = miss_grace
        self._streaks: dict[tuple[int, int], int] = {}
        self._misses: dict[tuple[int, int], int] = {}
        self._cooldowns: dict[tuple[int, int], int] = {}

    def step(self, candidates: dict) -> tuple[int, int, int, float] | None:
        """Feed one frame's candidate cells {(r,c): (confidence, class_id)}."""
        for cell in list(self._cooldowns):
            self._cooldowns[cell] -= 1
            if self._cooldowns[cell] <= 0:
                del self._cooldowns[cell]

        for cell in list(self._streaks):
            if cell in candidates:
                continue
            self._misses[cell] = self._misses.get(cell, 0) + 1
            if self._misses[cell] > self.miss_grace:
                del self._streaks[cell]
                del self._misses[cell]
        for cell in candidates:
            self._streaks[cell] = self._streaks.get(cell, 0) + 1
            self._misses.pop(cell, None)

        # Only cells PRESENT this frame may fire (a graced-absent cell must reappear
        # first — never prompt for something not currently detected).
        ready = [c for c in candidates if self._streaks.get(c, 0) >= self.promote_frames and c not in self._cooldowns]
        if not ready:
            return None
        # One prompt at a time: longest streak wins, confidence breaks ties.
        cell = max(ready, key=lambda c: (self._streaks[c], candidates[c][0]))
        conf, class_id = candidates[cell]
        self._cooldowns[cell] = self.cooldown_frames
        self._streaks.pop(cell, None)
        self._misses.pop(cell, None)
        return (cell[0], cell[1], class_id, conf)

    def reset(self) -> None:
        """Clear all state (session unbind / sync reset — a declined prompt resets sync)."""
        self._streaks.clear()
        self._misses.clear()
        self._cooldowns.clear()
