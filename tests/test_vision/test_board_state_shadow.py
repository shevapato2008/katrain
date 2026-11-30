"""drop_shadow_boxes: a stone's shadow boxed a second time (side light) is removed after dedup; real stones,
however tightly packed, are not. Geometry from the RK3562 daylight game (2026-09-23) and the labelled set
(kifu_24171); see superpowers/tracks/vision-optimizations/shadow-dedup/design.md."""

import logging
import random

from katrain.vision.board_state import (
    BLACK,
    SHADOW_MIN_OFFSET,
    WHITE,
    BoardStateExtractor,
    _overlap_of_smaller,
)
from katrain.vision.config import DEFAULT_MARGIN_CELLS, BoardConfig
from katrain.vision.parallax import ParallaxParams
from katrain.vision.stone_detector import Detection
from tests.test_vision.board_state_corpus import IMG, grid_to_px

CFG = BoardConfig(margin_cells=DEFAULT_MARGIN_CELLS)
DAYLIGHT_PARALLAX = ParallaxParams(nadir_fx=19.612, nadir_fy=9.0, k=0.989689)  # the 09-23 board's lock
CELL = 949 / 18  # px per cell in the 1056 px warp


def _box(x, y, cls, conf, w, h=None):
    h = w if h is None else h
    return Detection(
        x_center=x, y_center=y, class_id=cls, confidence=conf, bbox=(x - w / 2, y - h / 2, x + w / 2, y + h / 2)
    )


def _at(row, col, cls, conf, cells=1.1):
    x, y = grid_to_px(CFG, col, row)
    return _box(x, y, cls, conf, cells * CELL)


def _drop(dets, parallax=None):
    return BoardStateExtractor(CFG, parallax=parallax).drop_shadow_boxes(dets, IMG, IMG)


def _stubbed(positions):
    """An extractor whose grid positions are given exactly: {id(detection): (row, col)}."""
    ex = BoardStateExtractor(CFG)
    ex._positions = lambda d, w, h: (positions[id(d)][1], positions[id(d)][0]) * 2 + (True,)
    return ex


# G5 black stone in frame warped_09 and its shadow box at the two positions the live log recorded
G5 = Detection(x_center=360.33, y_center=792.29, class_id=0, confidence=0.50, bbox=(332.6, 761.8, 388.0, 822.8))
SHADOW_POSITIONS = ((388.82, 775.63), (387.02, 776.69))  # corrected column 6.501 / 6.467: 0.62 / 0.58 off a point


def _g5_shadow(x, y, conf=0.45):
    return _box(x, y, 0, conf, 49.9, 51.1)


def test_a_stones_shadow_box_is_dropped_and_the_stone_kept():
    for x, y in SHADOW_POSITIONS:
        assert _drop([G5, _g5_shadow(x, y)], DAYLIGHT_PARALLAX) == [G5]


def test_a_box_that_outscores_its_partner_is_never_dropped():
    """A shadow that outscores its stone (never seen live: 0 of 36) is left alone, exactly as before this step
    existed -- the step never deletes the higher-scoring box of a pair."""
    stone = Detection(G5.x_center, G5.y_center, 0, 0.45, G5.bbox)
    for x, y in SHADOW_POSITIONS:
        shadow = _g5_shadow(x, y, conf=0.50)
        assert _drop([stone, shadow], DAYLIGHT_PARALLAX) == [stone, shadow]


def test_two_touching_real_stones_are_both_kept():
    """kifu_24171 frame 098 (labelled set), deployed model's own boxes: two white stones pushed together.
    Their boxes overlap by 0.38 -- as much as a shadow. The left box sits 0.05 off its point and the right
    0.28, both under SHADOW_MIN_OFFSET; the right one also outscores the left. The first version of this
    fix merged one of them away (gate FAIL, 45 frames)."""
    left = Detection(
        315.4741413116455,
        895.2108535766602,
        1,
        0.3651,
        (287.62708053588864, 866.7678405761718, 343.32120208740236, 923.6538665771484),
    )
    right = Detection(
        354.6771755218506,
        897.7171234130859,
        1,
        0.4284,
        (322.0275512695312, 867.1066223144531, 387.3267997741699, 928.3276245117187),
    )
    assert _overlap_of_smaller(left.bbox, right.bbox) >= 0.27  # precondition: overlap alone would drop one
    assert _drop([left, right]) == [left, right]


def test_a_row_of_five_touching_same_colour_stones_is_kept():
    """Five-in-a-row stress case: every stone touches the next (0.95 cells apart) and the boxes are wide
    enough to overlap their neighbours by 0.30. The row drifts off the grid by 0.05 cells per stone."""
    row = [_at(9, 3 + 0.95 * k, WHITE - 1, 0.7, cells=1.35) for k in range(5)]
    assert all(_overlap_of_smaller(a.bbox, b.bbox) >= 0.27 for a, b in zip(row, row[1:]))  # precondition
    assert _drop(row) == row


def test_the_shadow_at_the_end_of_a_row_is_dropped_and_the_row_kept():
    row = [_at(9, 3 + 0.95 * k, WHITE - 1, 0.7, cells=1.35) for k in range(5)]
    shadow = _at(9, 3 + 0.95 * 4 + 0.6, BLACK - 1, 0.45, cells=1.0)
    assert _drop([*row, shadow]) == row


def test_a_stone_pushed_off_its_point_toward_its_shadow_is_kept():
    """A stone 0.4 cells off its point, its shadow box 0.6 further out -- landing on the next point. Geometry
    alone would call the STONE the shadow (it is the one between points); it scored higher, so it stays."""
    stone = _at(9, 5.4, BLACK - 1, 0.7, cells=1.1)
    shadow = _at(9, 6.0, BLACK - 1, 0.45, cells=1.0)
    assert _overlap_of_smaller(stone.bbox, shadow.bbox) >= 0.27  # precondition: the pair qualifies on overlap
    assert _drop([stone, shadow]) == [stone, shadow]


def test_a_box_is_only_a_shadow_of_a_box_nearer_a_point():
    """Two overlapping boxes both between points: the one nearer a point is not the other one's shadow, even
    when it scored lower."""
    nearer = _at(9, 5.38, BLACK - 1, 0.40, cells=1.1)
    farther = _at(9, 5.55, BLACK - 1, 0.60, cells=1.1)
    assert _overlap_of_smaller(nearer.bbox, farther.bbox) >= 0.27  # precondition
    assert _drop([nearer, farther]) == [nearer, farther]


def test_overlap_threshold_boundary():
    # Two 50 px squares dx apart: overlap = (50 - dx) / 50; dx = 36.5 gives exactly the double 0.27.
    near, far_at, far_below = _box(100, 100, 0, 0.9, 50), _box(136.5, 100, 0, 0.8, 50), _box(137, 100, 0, 0.8, 50)
    ex = _stubbed({id(near): (0.0, 0.0), id(far_at): (0.0, 0.5), id(far_below): (0.0, 0.5)})
    assert ex.drop_shadow_boxes([near, far_at], IMG, IMG) == [near]
    assert ex.drop_shadow_boxes([near, far_below], IMG, IMG) == [near, far_below]


def test_offset_threshold_boundary():
    near, far = _box(100, 100, 0, 0.9, 50), _box(120, 100, 0, 0.8, 50)
    assert SHADOW_MIN_OFFSET == 0.35
    at = _stubbed({id(near): (0.0, 0.0), id(far): (0.0, 0.35)})  # exactly 0.35 (0.35 - round(0.35) == 0.35)
    below = _stubbed({id(near): (0.0, 0.0), id(far): (0.0, 0.34)})
    assert at.drop_shadow_boxes([near, far], IMG, IMG) == [near]
    assert below.drop_shadow_boxes([near, far], IMG, IMG) == [near, far]


def test_side_ratio_boundary():
    big_at, big_above, small = _box(100, 100, 0, 0.9, 100), _box(100, 100, 0, 0.9, 105), _box(150, 100, 0, 0.8, 50)
    ex = _stubbed({id(big_at): (0.0, 0.0), id(big_above): (0.0, 0.0), id(small): (0.0, 0.5)})
    assert ex.drop_shadow_boxes([big_at, small], IMG, IMG) == [big_at]  # side ratio exactly 2.0
    assert ex.drop_shadow_boxes([big_above, small], IMG, IMG) == [big_above, small]  # 2.1


def test_a_big_box_does_not_make_the_stones_under_it_shadows():
    """A hand read as one big box (3x a stone) sitting on a point, scoring higher than everything under it. A stone
    under it pushed 0.4 cells off its point is fully inside the hand box (overlap 1.0), nearer-a-point and
    confidence both point at the stone -- only the side-ratio guard keeps it."""
    hand = _at(9, 9, BLACK - 1, 0.9, cells=3.0)
    stones = [_at(9, 8.6, WHITE - 1, 0.6), _at(9, 10, BLACK - 1, 0.7), _at(10, 9, WHITE - 1, 0.8)]
    assert _overlap_of_smaller(stones[0].bbox, hand.bbox) == 1.0  # precondition
    assert _drop([hand, *stones]) == [hand, *stones]


def test_led_boxes_are_never_dropped():
    stone, lamp = _at(9, 9, BLACK - 1, 0.8), _at(9, 9.5, 2, 0.7)  # led_red, half a cell off, overlapping
    assert _drop([stone, lamp]) == [stone, lamp]


def test_boxes_without_area_or_finite_position_pass_through():
    stone = _at(9, 9, BLACK - 1, 0.8)
    x, y = grid_to_px(CFG, 9.5, 9)
    flat = Detection(x, y, 0, 0.7, (x - 25, y, x + 25, y))
    no_x = Detection(float("nan"), y, 0, 0.7, (x - 25, y - 25, x + 25, y + 25))
    no_y = Detection(x, float("nan"), 0, 0.7, (x - 25, y - 25, x + 25, y + 25))
    far = Detection(float("inf"), y, 0, 0.7, (x - 25, y - 25, x + 25, y + 25))
    dets = [stone, flat, no_x, no_y, far]
    assert _drop(dets) == dets


def test_the_result_does_not_depend_on_input_order():
    row = [_at(9, 3 + 0.95 * k, WHITE - 1, 0.7, cells=1.35) for k in range(5)]
    dets = [*row, _at(9, 3 + 0.95 * 4 + 0.6, BLACK - 1, 0.45, cells=1.0), G5, _g5_shadow(*SHADOW_POSITIONS[0])]
    want = {id(d) for d in _drop(dets, DAYLIGHT_PARALLAX)}
    rng = random.Random(7)
    for _ in range(20):
        shuffled = dets[:]
        rng.shuffle(shuffled)
        assert {id(d) for d in _drop(shuffled, DAYLIGHT_PARALLAX)} == want


def test_the_worker_drops_a_shadow_before_the_board_sees_it():
    """Production wiring: the in-process worker applies the step to what the detector returns. Without it,
    the shadow (0.45, above the 0.40 add threshold) becomes a black stone on the empty point beside the
    stone; the test harness replaces only the detector, so this runs the real loop."""
    from tests.test_vision.test_sustain_threshold import _run

    stone = _at(10, 10, BLACK - 1, 0.8, cells=1.05)
    shadow = _at(10, 10.6, BLACK - 1, 0.45, cells=1.0)
    plain = BoardStateExtractor(CFG).detections_to_board(
        [stone, shadow], img_w=IMG, img_h=IMG, occupancy_aware=True, add_threshold=0.40
    )
    assert plain[10][11] == BLACK  # precondition: without the step the shadow lands on (10, 11)
    board, _ = _run({"confidence_threshold": 0.40, "confidence_keep": 0.30}, [[stone, shadow]] * 6)
    assert int(board[10][10]) == BLACK and int(board[10][11]) == 0


def test_the_worker_logs_how_many_shadow_boxes_it_dropped(caplog):
    """The board test must see the step fire, not infer it from silence."""
    from tests.test_vision.test_sustain_threshold import _run

    stone = _at(10, 10, BLACK - 1, 0.8, cells=1.05)
    shadow = _at(10, 10.6, BLACK - 1, 0.45, cells=1.0)
    caplog.set_level(logging.INFO, logger="katrain.vision.worker_inprocess")
    _run({"confidence_threshold": 0.40, "confidence_keep": 0.30}, [[stone, shadow]] * 30)
    records = [r for r in caplog.records if r.message.startswith("vision: ")]
    assert len(records) == 1
    assert "shadow=30," in records[0].message


def _brute_force_drop_shadow_boxes(extractor: BoardStateExtractor, detections: list[Detection], img_w: int, img_h: int):
    import math
    from katrain.vision.board_state import SHADOW_MAX_SIDE_RATIO, SHADOW_MIN_OFFSET, SHADOW_OVERLAP_MIN
    from katrain.vision.classes import STONE_CLASS_IDS

    stones = [
        i
        for i, d in enumerate(detections)
        if d.class_id in STONE_CLASS_IDS
        and math.isfinite(d.x_center)
        and math.isfinite(d.y_center)
        and d.bbox[2] - d.bbox[0] > 0
        and d.bbox[3] - d.bbox[1] > 0
    ]
    offset = {}
    side = {}
    for i in stones:
        d = detections[i]
        _, _, fx, fy, _ = extractor._positions(d, img_w, img_h)
        offset[i] = math.hypot(fy - round(fy), fx - round(fx))
        side[i] = (d.bbox[2] - d.bbox[0] + d.bbox[3] - d.bbox[1]) / 2.0
    shadows = set()
    for i in stones:
        if offset[i] < SHADOW_MIN_OFFSET:
            continue
        box, conf = detections[i].bbox, detections[i].confidence
        for j in stones:
            if j == i or offset[j] >= offset[i] or detections[j].confidence < conf:
                continue
            other = detections[j].bbox
            if other[0] >= box[2] or box[0] >= other[2] or other[1] >= box[3] or box[1] >= other[3]:
                continue
            smaller, larger = (side[i], side[j]) if side[i] < side[j] else (side[j], side[i])
            if larger <= SHADOW_MAX_SIDE_RATIO * smaller and _overlap_of_smaller(box, other) >= SHADOW_OVERLAP_MIN:
                shadows.add(i)
                break
    return [d for i, d in enumerate(detections) if i not in shadows]


def test_drop_shadow_boxes_spatial_grid_matches_bruteforce_on_dense_100_stone_boards():
    rng = random.Random(20261130)
    ex = BoardStateExtractor(CFG, parallax=DAYLIGHT_PARALLAX)

    for trial in range(10):
        cells = [(r, c) for r in range(19) for c in range(19)]
        rng.shuffle(cells)
        chosen = cells[:100]
        dets: list[Detection] = []
        for idx, (r, c) in enumerate(chosen):
            cls = idx % 2
            jitter_r = rng.uniform(-0.18, 0.18)
            jitter_c = rng.uniform(-0.18, 0.18)
            dets.append(_at(r + jitter_r, c + jitter_c, cls, rng.uniform(0.55, 0.96), cells=rng.uniform(0.98, 1.18)))
            if idx % 5 == 0:
                # Shadow box offset 0.40-0.65 cells with lower confidence
                sr = r + rng.choice((-0.55, 0.55, 0.0))
                sc = c + (0.55 if sr == r else rng.uniform(-0.2, 0.2))
                dets.append(_at(sr, sc, cls, rng.uniform(0.30, 0.50), cells=rng.uniform(0.95, 1.10)))
            if idx % 25 == 0:
                dets.append(_at(r, c, 2, 0.85, cells=0.8))  # LED box must never be dropped
        rng.shuffle(dets)
        got = ex.drop_shadow_boxes(dets, IMG, IMG)
        expected = _brute_force_drop_shadow_boxes(ex, dets, IMG, IMG)
        assert got == expected, f"Mismatch on dense trial {trial}"


def test_drop_shadow_boxes_half_cell_boundary_split_matches_bruteforce():
    """Overlapping boxes straddling a .5 grid boundary (round(9.49)=9 vs round(10.51)=11) must still match
    brute-force intersection checks."""
    ex = BoardStateExtractor(CFG)

    # Case 1: 1.0-cell stone at (9.0, 10.51) + 1.8-cell shadow at (9.3, 9.49)
    stone_1 = _at(9.0, 10.51, BLACK - 1, 0.85, cells=1.0)
    shadow_1 = _at(9.3, 9.49, BLACK - 1, 0.45, cells=1.8)
    expected_1 = _brute_force_drop_shadow_boxes(ex, [stone_1, shadow_1], IMG, IMG)
    assert expected_1 == [stone_1]  # precondition: brute force drops the shadow
    assert ex.drop_shadow_boxes([stone_1, shadow_1], IMG, IMG) == expected_1

    # Case 2: equal 1.5-cell boxes straddling 9.49 / 10.51
    stone_2 = _at(9.0, 10.51, BLACK - 1, 0.85, cells=1.5)
    shadow_2 = _at(9.2, 9.49, BLACK - 1, 0.45, cells=1.5)
    expected_2 = _brute_force_drop_shadow_boxes(ex, [stone_2, shadow_2], IMG, IMG)
    assert expected_2 == [stone_2]  # precondition: brute force drops the shadow
    assert ex.drop_shadow_boxes([stone_2, shadow_2], IMG, IMG) == expected_2


def test_drop_shadow_boxes_border_parallax_discontinuity_matches_bruteforce():
    """Off-board shadow (on_board=False, raw col=-0.52) overlapping an on-board border stone (on_board=True,
    raw col=-0.35 pulled inward by parallax) must still match brute-force even when corrected grid cells differ by 2."""
    parallax = ParallaxParams(nadir_fx=19.6, nadir_fy=9.0, k=0.94)
    ex = BoardStateExtractor(CFG, parallax=parallax)

    border_stone = _at(9.0, -0.35, BLACK - 1, 0.85, cells=1.1)
    off_board_shadow = _at(9.0, -0.52, BLACK - 1, 0.45, cells=1.1)

    _, _, fx_s, _, on_s = ex._positions(border_stone, IMG, IMG)
    _, _, fx_sh, _, on_sh = ex._positions(off_board_shadow, IMG, IMG)
    assert on_s is True and on_sh is False
    assert abs(round(fx_s) - round(fx_sh)) >= 2  # precondition: grid-cell buckets are >= 2 apart

    expected = _brute_force_drop_shadow_boxes(ex, [border_stone, off_board_shadow], IMG, IMG)
    assert expected == [border_stone]  # precondition: brute force drops the shadow
    assert ex.drop_shadow_boxes([border_stone, off_board_shadow], IMG, IMG) == expected
