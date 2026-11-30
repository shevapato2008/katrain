"""Shared Go rules validation for physical parent boards and capture subsets.

Reuses KaTrain's authoritative ``BaseGame._validate_move_and_update_chains`` on
a copied board/chains snapshot without mutating the live game tree.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass

import numpy as np

from katrain.core.game import IllegalMoveException
from katrain.core.sgf_parser import Move
from katrain.vision.board_state import BLACK, EMPTY, WHITE


@dataclass(frozen=True)
class ParentBoardValidationResult:
    ok: bool
    reason: str
    captured_cells: frozenset[tuple[int, int]]
    remaining_captures: frozenset[tuple[int, int]]
    missing_unrelated: tuple[tuple[int, int, int], ...]
    extra_unrelated: tuple[tuple[int, int, int], ...]
    wrong_color: tuple[tuple[int, int, int, int], ...]


def _clone_game_state(game):
    trial = copy.copy(game)
    trial.board = copy.deepcopy(game.board)
    trial.chains = copy.deepcopy(game.chains)
    trial.prisoners = list(game.prisoners)
    trial.last_capture = list(game.last_capture)
    return trial


def _simulate_move(game, col: int, gtp_row: int, player: str) -> tuple[object, frozenset[tuple[int, int]]]:
    if player not in ("B", "W"):
        raise IllegalMoveException(f"Invalid player {player!r}")
    board_size_x, board_size_y = game.board_size
    if not (0 <= col < board_size_x and 0 <= gtp_row < board_size_y):
        raise IllegalMoveException(f"Move ({col}, {gtp_row}) outside of board coordinates")
    trial = _clone_game_state(game)
    trial._validate_move_and_update_chains(Move((col, gtp_row), player=player), ignore_ko=False)
    captured = frozenset(
        (int(board_size_y - 1 - m.coords[1]), int(m.coords[0])) for m in trial.last_capture if not m.is_pass
    )
    return trial, captured


def legal_capture_cells(game, col: int, row: int, player: str) -> frozenset[tuple[int, int]]:
    """Return vision-grid ``(vr, vc)`` cells captured if ``player`` plays ``(col, row)`` (GTP coords).

    Returns ``frozenset()`` if the move is illegal on ``game``'s current position.
    """
    try:
        _, captured = _simulate_move(game, col, row, player)
    except IllegalMoveException:
        return frozenset()
    return captured


def _empty_result(ok: bool, reason: str) -> ParentBoardValidationResult:
    return ParentBoardValidationResult(
        ok=ok,
        reason=reason,
        captured_cells=frozenset(),
        remaining_captures=frozenset(),
        missing_unrelated=(),
        extra_unrelated=(),
        wrong_color=(),
    )


def validate_physical_parent_board(
    game,
    expected_board: np.ndarray,
    observed_board: np.ndarray,
    move_row: int,
    move_col: int,
    move_color: int,
    *,
    allow_opposite_extra: bool = False,
) -> ParentBoardValidationResult:
    """Validate an observed physical board against ``expected_board`` + candidate move.

    Allows 0-removed, partially-removed, and fully-removed legal captures
    (``missing <= captured_cells``), while rejecting unrelated missing stones,
    wrong-color stones, and unexpected extra stones (except a single legal
    opposite-color follow-up stone when ``allow_opposite_extra=True``).
    """
    board_size_x, board_size_y = game.board_size
    if expected_board.shape != (board_size_y, board_size_x) or observed_board.shape != (
        board_size_y,
        board_size_x,
    ):
        return _empty_result(False, "board_shape_mismatch")
    if move_color not in (BLACK, WHITE):
        return _empty_result(False, "invalid_color")
    if not (0 <= move_row < board_size_y and 0 <= move_col < board_size_x):
        return _empty_result(False, "out_of_bounds")

    player = "B" if move_color == BLACK else "W"
    gtp_row = board_size_y - 1 - move_row

    trial = None
    captured_cells: frozenset[tuple[int, int]] = frozenset()
    illegal_reason = ""
    try:
        trial, captured_cells = _simulate_move(game, move_col, gtp_row, player)
    except IllegalMoveException:
        illegal_reason = "illegal_move"

    missing_unrelated: list[tuple[int, int, int]] = []
    extra_candidates: list[tuple[int, int, int]] = []
    wrong_color: list[tuple[int, int, int, int]] = []

    exp_move = int(expected_board[move_row, move_col])
    obs_move = int(observed_board[move_row, move_col])
    if exp_move != EMPTY:
        if obs_move == EMPTY:
            missing_unrelated.append((int(move_row), int(move_col), exp_move))
        elif obs_move != exp_move:
            wrong_color.append((int(move_row), int(move_col), exp_move, obs_move))
    elif obs_move != EMPTY and obs_move != move_color:
        wrong_color.append((int(move_row), int(move_col), int(move_color), obs_move))

    diff_rows, diff_cols = np.where(expected_board != observed_board)
    for raw_r, raw_c in zip(diff_rows, diff_cols):
        r, c = int(raw_r), int(raw_c)
        if r == move_row and c == move_col:
            continue
        exp = int(expected_board[r, c])
        obs = int(observed_board[r, c])
        if exp != EMPTY and obs == EMPTY:
            if (r, c) not in captured_cells:
                missing_unrelated.append((r, c, exp))
        elif exp != EMPTY and obs != EMPTY:
            wrong_color.append((r, c, exp, obs))
        elif exp == EMPTY and obs != EMPTY:
            extra_candidates.append((r, c, obs))

    remaining_captures = frozenset(
        (r, c)
        for r, c in captured_cells
        if int(observed_board[r, c]) != EMPTY and int(observed_board[r, c]) == int(expected_board[r, c])
    )

    extra_unrelated = list(extra_candidates)
    if allow_opposite_extra and trial is not None and len(extra_candidates) == 1:
        er, ec, e_clr = extra_candidates[0]
        opp_color = WHITE if move_color == BLACK else BLACK
        if e_clr == opp_color:
            opp_player = "B" if opp_color == BLACK else "W"
            e_gtp_row = board_size_y - 1 - er
            try:
                trial._validate_move_and_update_chains(Move((ec, e_gtp_row), player=opp_player), ignore_ko=False)
                extra_unrelated = []
            except IllegalMoveException:
                pass

    missing_tuple = tuple(sorted(missing_unrelated))
    extra_tuple = tuple(sorted(extra_unrelated))
    wrong_tuple = tuple(sorted(wrong_color))

    if illegal_reason:
        ok, reason = False, illegal_reason
    elif exp_move != EMPTY:
        ok, reason = False, "occupied"
    elif obs_move == EMPTY:
        ok, reason = False, "move_not_observed"
    elif wrong_tuple:
        ok, reason = False, "wrong_color"
    elif missing_tuple:
        ok, reason = False, "missing_unrelated"
    elif extra_tuple:
        ok, reason = False, "extra_unrelated"
    else:
        ok, reason = True, "ok"

    return ParentBoardValidationResult(
        ok=ok,
        reason=reason,
        captured_cells=captured_cells,
        remaining_captures=remaining_captures,
        missing_unrelated=missing_tuple,
        extra_unrelated=extra_tuple,
        wrong_color=wrong_tuple,
    )
