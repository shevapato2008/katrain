"""Tests for shared Go rule parent-board & capture-subset validation."""

import numpy as np

from katrain.core.game import BaseGame
from katrain.core.sgf_parser import Move
from katrain.vision.board_state import BLACK, EMPTY, WHITE
from katrain.vision.sync import game_state_stones_to_board
from katrain.web.core.move_validation import (
    ParentBoardValidationResult,
    legal_capture_cells,
    validate_physical_parent_board,
)


class _FakeKatrain:
    def config(self, key):
        return {
            "game/size": 19,
            "game/komi": 6.5,
            "game/rules": "japanese",
            "game/handicap": 0,
        }.get(key)


def _to_gtp(vr: int, vc: int, board_size: int = 19) -> tuple[int, int]:
    return vc, board_size - 1 - vr


def _build_game(black_vr_vc: list[tuple[int, int]], white_vr_vc: list[tuple[int, int]], board_size: int = 19):
    """Build a BaseGame with given alternating stones (equal counts -> Black to play)."""
    assert len(black_vr_vc) == len(white_vr_vc)
    game = BaseGame(_FakeKatrain(), game_properties={"SZ": board_size, "RU": "japanese"}, bypass_config=True)
    for (br, bc), (wr, wc) in zip(black_vr_vc, white_vr_vc):
        game.play(Move(_to_gtp(br, bc, board_size), player="B"))
        game.play(Move(_to_gtp(wr, wc, board_size), player="W"))
    expected = game_state_stones_to_board([[s.player, list(s.coords)] for s in game.stones], board_size)
    return game, expected


def test_legal_capture_subsets_all_three_removal_states():
    # White 2x2 group at (5,5),(5,6),(6,5),(6,6); Black surrounds 7 of 8 liberties.
    white_target = [(5, 5), (5, 6), (6, 5), (6, 6)]
    white_away = [(15, 15), (15, 16), (16, 15)]
    black_surround = [(4, 5), (4, 6), (5, 4), (6, 4), (7, 5), (7, 6), (5, 7)]
    game, expected = _build_game(black_surround, white_target + white_away)
    node_before = game.current_node
    stones_before = set(game.stones)

    move_r, move_c = 6, 7
    col, gtp_r = _to_gtp(move_r, move_c)
    captured = legal_capture_cells(game, col, gtp_r, "B")
    assert captured == frozenset(white_target)

    # 1) 0 stones removed
    obs_none = expected.copy()
    obs_none[move_r, move_c] = BLACK
    res_none = validate_physical_parent_board(game, expected, obs_none, move_r, move_c, BLACK)
    assert isinstance(res_none, ParentBoardValidationResult)
    assert res_none.ok is True
    assert res_none.captured_cells == frozenset(white_target)
    assert res_none.remaining_captures == frozenset(white_target)
    assert res_none.missing_unrelated == ()
    assert res_none.extra_unrelated == ()
    assert res_none.wrong_color == ()

    # 2) 2 of 4 removed
    obs_partial = obs_none.copy()
    obs_partial[5, 5] = EMPTY
    obs_partial[5, 6] = EMPTY
    res_partial = validate_physical_parent_board(game, expected, obs_partial, move_r, move_c, BLACK)
    assert res_partial.ok is True
    assert res_partial.captured_cells == frozenset(white_target)
    assert res_partial.remaining_captures == frozenset({(6, 5), (6, 6)})

    # 3) All 4 removed
    obs_all = obs_none.copy()
    for r, c in white_target:
        obs_all[r, c] = EMPTY
    res_all = validate_physical_parent_board(game, expected, obs_all, move_r, move_c, BLACK)
    assert res_all.ok is True
    assert res_all.captured_cells == frozenset(white_target)
    assert res_all.remaining_captures == frozenset()

    # Game tree and live state must remain untouched
    assert game.current_node is node_before
    assert set(game.stones) == stones_before


def test_large_group_12_stones_captured_and_removed_passes_parent_check():
    # 3x4 White block at rows 4..6, cols 4..7 (12 stones)
    white_12 = [(r, c) for r in range(4, 7) for c in range(4, 8)]
    assert len(white_12) == 12
    # 14 perimeter cells; Black holds 13, leaving (6, 8) as the sole liberty
    black_13 = (
        [(3, c) for c in range(4, 8)] + [(7, c) for c in range(4, 8)] + [(r, 3) for r in range(4, 7)] + [(4, 8), (5, 8)]
    )
    assert len(black_13) == 13
    game, expected = _build_game(black_13, white_12 + [(16, 16)])

    observed = expected.copy()
    for r, c in white_12:
        observed[r, c] = EMPTY
    observed[6, 8] = BLACK

    res = validate_physical_parent_board(game, expected, observed, 6, 8, BLACK)
    assert res.ok is True
    assert res.captured_cells == frozenset(white_12)
    assert res.remaining_captures == frozenset()
    assert res.missing_unrelated == ()


def test_unrelated_missing_or_wrong_color_or_extra_stone_fails():
    game, expected = _build_game([(3, 3), (10, 11)], [(3, 4), (10, 10)])
    move_r, move_c = 15, 15

    # Unrelated missing stone at (10, 10)
    obs_missing = expected.copy()
    obs_missing[10, 10] = EMPTY
    obs_missing[move_r, move_c] = BLACK
    res_missing = validate_physical_parent_board(game, expected, obs_missing, move_r, move_c, BLACK)
    assert res_missing.ok is False
    assert res_missing.missing_unrelated == ((10, 10, WHITE),)

    # Wrong color on occupied cell (3, 4)
    obs_wrong = expected.copy()
    obs_wrong[3, 4] = BLACK
    obs_wrong[move_r, move_c] = BLACK
    res_wrong = validate_physical_parent_board(game, expected, obs_wrong, move_r, move_c, BLACK)
    assert res_wrong.ok is False
    assert res_wrong.wrong_color == ((3, 4, WHITE, BLACK),)

    # Unrelated extra stone at (12, 12)
    obs_extra = expected.copy()
    obs_extra[12, 12] = BLACK
    obs_extra[move_r, move_c] = BLACK
    res_extra = validate_physical_parent_board(game, expected, obs_extra, move_r, move_c, BLACK)
    assert res_extra.ok is False
    assert res_extra.extra_unrelated == ((12, 12, BLACK),)


def test_local_rapid_black_and_white_opposite_extra_allowed_only_when_legal():
    # Legal rapid adjacent opposite move: Black plays (5, 5), White plays (5, 6)
    game, expected = _build_game([(3, 3)], [(15, 15)])
    obs_rapid = expected.copy()
    obs_rapid[5, 5] = BLACK
    obs_rapid[5, 6] = WHITE

    res_allowed = validate_physical_parent_board(game, expected, obs_rapid, 5, 5, BLACK, allow_opposite_extra=True)
    assert res_allowed.ok is True
    assert res_allowed.extra_unrelated == ()

    res_disallowed = validate_physical_parent_board(game, expected, obs_rapid, 5, 5, BLACK, allow_opposite_extra=False)
    assert res_disallowed.ok is False
    assert res_disallowed.extra_unrelated == ((5, 6, WHITE),)

    # Illegal opposite extra: suicide at corner (0, 0) when Black plays (1, 0) after holding (0, 1)
    game_sui, expected_sui = _build_game([(0, 1)], [(15, 15)])
    obs_sui = expected_sui.copy()
    obs_sui[1, 0] = BLACK
    obs_sui[0, 0] = WHITE  # single-stone suicide for White
    res_sui = validate_physical_parent_board(game_sui, expected_sui, obs_sui, 1, 0, BLACK, allow_opposite_extra=True)
    assert res_sui.ok is False
    assert res_sui.extra_unrelated == ((0, 0, WHITE),)

    # Illegal opposite extra: placed on an already-occupied cell (0, 1)
    obs_occ = expected_sui.copy()
    obs_occ[1, 0] = BLACK
    obs_occ[0, 1] = WHITE  # overwrites existing Black stone
    res_occ = validate_physical_parent_board(game_sui, expected_sui, obs_occ, 1, 0, BLACK, allow_opposite_extra=True)
    assert res_occ.ok is False
    assert res_occ.wrong_color == ((0, 1, BLACK, WHITE),)


def test_illegal_candidate_move_ko_and_9x9_coords_and_no_mutation():
    # Simple Ko on 9x9:
    # Black at (1, 0), (0, 1), (2, 1); White at (1, 2), (0, 2) -> wait: classic ko around (1, 1) & (1, 2):
    # Vision row 0..8, col 0..8:
    # B: (0, 1), (1, 0), (2, 1)
    # W: (0, 2), (1, 3), (2, 2), (1, 1)
    # Black plays (1, 2) capturing White (1, 1) -> then White retaking (1, 1) is illegal Ko!
    game, _ = _build_game(
        [(0, 1), (1, 0), (2, 1), (8, 8)],
        [(0, 2), (1, 3), (2, 2), (1, 1)],
        board_size=9,
    )
    game.play(Move(_to_gtp(1, 2, 9), player="B"))  # captures (1, 1)
    expected_after_cap = game_state_stones_to_board([[s.player, list(s.coords)] for s in game.stones], 9)
    last_cap_before = list(game.last_capture)
    prisoners_before = list(game.prisoners)

    # White immediately tries to retake (1, 1) -> illegal Ko!
    obs_ko = expected_after_cap.copy()
    obs_ko[1, 1] = WHITE
    res_ko = validate_physical_parent_board(game, expected_after_cap, obs_ko, 1, 1, WHITE)
    assert res_ko.ok is False
    assert res_ko.reason == "illegal_move"
    assert game.last_capture == last_cap_before
    assert game.prisoners == prisoners_before
