import pytest

from katrain.vision.exposure_suppression import (
    SUPPRESSION_LADDER,
    ExposureMetrics,
    ExposureSuppressionPlanner,
    SuppressionResult,
    classify_suppression_metrics,
    hard_gates_pass,
    is_in_convergence_band,
    needs_suppression,
)


def test_exposure_metrics_requires_paired_board_fields():
    with pytest.raises(ValueError, match="paired"):
        ExposureMetrics(whole_median=140.0, whole_clip_frac=0.0, board_median=180.0)
    with pytest.raises(ValueError, match="paired"):
        ExposureMetrics(whole_median=140.0, whole_clip_frac=0.0, board_clip_frac=0.01)


def test_predicates_whole_frame_dark_normal_over_and_highlight_clip():
    dark = ExposureMetrics(whole_median=95.0, whole_clip_frac=0.0)
    normal = ExposureMetrics(whole_median=150.0, whole_clip_frac=0.01)
    bright_med = ExposureMetrics(whole_median=195.0, whole_clip_frac=0.02)
    glare_spot = ExposureMetrics(whole_median=155.0, whole_clip_frac=0.18)
    edge_clip = ExposureMetrics(whole_median=150.0, whole_clip_frac=0.10)

    assert not needs_suppression(dark)
    assert not is_in_convergence_band(dark)
    assert hard_gates_pass(dark)
    assert classify_suppression_metrics(dark) == "ok"

    assert not needs_suppression(normal)
    assert is_in_convergence_band(normal)
    assert hard_gates_pass(normal)
    assert classify_suppression_metrics(normal) == "ok"

    assert needs_suppression(bright_med)
    assert not is_in_convergence_band(bright_med)
    assert hard_gates_pass(bright_med)
    assert classify_suppression_metrics(bright_med) == "over"

    assert needs_suppression(glare_spot)
    assert not is_in_convergence_band(glare_spot)
    assert classify_suppression_metrics(glare_spot) == "over"

    assert needs_suppression(edge_clip)
    assert classify_suppression_metrics(edge_clip) == "over"


def test_predicates_board_roi_allows_dark_surround_and_enforces_whole_safety():
    sunlit_board = ExposureMetrics(whole_median=145.0, whole_clip_frac=0.02, board_median=236.0, board_clip_frac=0.18)
    assert needs_suppression(sunlit_board)
    assert not is_in_convergence_band(sunlit_board)
    assert not hard_gates_pass(sunlit_board)
    assert classify_suppression_metrics(sunlit_board) == "over"

    suppressed = ExposureMetrics(whole_median=85.0, whole_clip_frac=0.0, board_median=155.0, board_clip_frac=0.0)
    assert not needs_suppression(suppressed)
    assert is_in_convergence_band(suppressed)
    assert hard_gates_pass(suppressed)
    assert classify_suppression_metrics(suppressed) == "ok"

    whole_blown_board_ok = ExposureMetrics(
        whole_median=246.0, whole_clip_frac=0.12, board_median=155.0, board_clip_frac=0.0
    )
    assert needs_suppression(whole_blown_board_ok)
    assert not hard_gates_pass(whole_blown_board_ok)
    assert not is_in_convergence_band(whole_blown_board_ok)
    assert classify_suppression_metrics(whole_blown_board_ok) == "over"

    crushed_surround = ExposureMetrics(whole_median=38.0, whole_clip_frac=0.0, board_median=115.0, board_clip_frac=0.0)
    assert not hard_gates_pass(crushed_surround)
    assert not is_in_convergence_band(crushed_surround)
    assert classify_suppression_metrics(crushed_surround) == "under"


def test_planner_stops_at_first_ok_step_and_next_exposure_is_idempotent():
    planner = ExposureSuppressionPlanner()
    assert planner.next_exposure() == 100.0
    assert planner.next_exposure() == 100.0
    assert planner.observe(100.0, ExposureMetrics(210.0, 0.12)) == "continue"
    assert planner.next_exposure() == 50.0
    assert planner.observe(50.0, ExposureMetrics(145.0, 0.01)) == "accepted"
    assert planner.accepted is True
    assert planner.best_exposure == 50.0
    assert planner.next_exposure() is None


def test_planner_overshoot_refines_midpoint_bounded():
    planner = ExposureSuppressionPlanner()
    assert planner.next_exposure() == 100.0
    assert planner.observe(100.0, ExposureMetrics(220.0, 0.25)) == "continue"
    assert planner.next_exposure() == 50.0
    assert planner.observe(50.0, ExposureMetrics(55.0, 0.0)) == "continue"
    assert planner.next_exposure() == 75.0
    assert planner.observe(75.0, ExposureMetrics(135.0, 0.01)) == "accepted"
    assert planner.accepted is True
    assert planner.best_exposure == 75.0


def test_planner_step0_overshoot_refines_both_directions_within_max_refinements():
    planner = ExposureSuppressionPlanner()
    assert planner.next_exposure() == 100.0
    assert planner.observe(100.0, ExposureMetrics(52.0, 0.0)) == "continue"
    assert planner.next_exposure() == 133.0
    assert planner.observe(133.0, ExposureMetrics(60.0, 0.0)) == "continue"
    assert planner.next_exposure() == 150.0
    assert planner.observe(150.0, ExposureMetrics(150.0, 0.01)) == "accepted"
    assert planner.best_exposure == 150.0

    planner2 = ExposureSuppressionPlanner()
    assert planner2.observe(100.0, ExposureMetrics(52.0, 0.0)) == "continue"
    assert planner2.next_exposure() == 133.0
    assert planner2.observe(133.0, ExposureMetrics(60.0, 0.0)) == "continue"
    assert planner2.next_exposure() == 150.0
    assert planner2.observe(150.0, ExposureMetrics(62.0, 0.0)) == "exhausted"
    assert planner2.next_exposure() is None


def test_planner_exhausts_without_refinement_when_always_overexposed():
    planner = ExposureSuppressionPlanner()
    tried = []
    outcome = None
    while (exp := planner.next_exposure()) is not None:
        tried.append(exp)
        outcome = planner.observe(exp, ExposureMetrics(252.0, 0.70))
    assert tuple(tried) == SUPPRESSION_LADDER
    assert outcome == "exhausted"
    assert planner.accepted is False
    assert planner.best_exposure is None
    assert planner.last_over_exposure == SUPPRESSION_LADDER[-1]


def test_planner_tracks_best_hard_valid_when_target_band_missed():
    planner = ExposureSuppressionPlanner()
    assert planner.next_exposure() == 100.0
    assert planner.observe(100.0, ExposureMetrics(225.0, 0.12)) == "continue"
    assert planner.next_exposure() == 50.0
    assert planner.observe(50.0, ExposureMetrics(50.0, 0.0)) == "continue"
    assert planner.next_exposure() == 75.0
    assert planner.observe(75.0, ExposureMetrics(58.0, 0.0)) == "continue"
    assert planner.next_exposure() == 88.0
    assert planner.observe(88.0, ExposureMetrics(200.0, 0.05)) == "exhausted"
    assert planner.accepted is False
    assert planner.best_exposure == 88.0


def test_suppression_result_and_planner_min_step_delta():
    initial = ExposureMetrics(whole_median=220.0, whole_clip_frac=0.20)
    final = ExposureMetrics(whole_median=150.0, whole_clip_frac=0.01)
    result = SuppressionResult(
        succeeded=True,
        reason="accepted",
        applied_exposure=50.0,
        steps=2,
        initial_metrics=initial,
        final_metrics=final,
    )
    assert result.succeeded is True
    assert result.applied_exposure == 50.0
    assert result.final_metrics == final

    planner = ExposureSuppressionPlanner(ladder=(10.0, 8.0), min_step_delta=2.0)
    assert planner.observe(10.0, ExposureMetrics(220.0, 0.2)) == "continue"
    # Interval [8.0, 10.0] has width 2.0 == min_step_delta -> midpoint 9.0 is still valid (>8, <10).
    assert planner.observe(8.0, ExposureMetrics(55.0, 0.0)) == "continue"
    assert planner.next_exposure() == 9.0
    # Once 9.0 is also "under", interval [9.0, 10.0] has width 1.0 < min_step_delta -> exhausted.
    assert planner.observe(9.0, ExposureMetrics(58.0, 0.0)) == "exhausted"
    assert planner.next_exposure() is None
    assert planner.best_metrics == ExposureMetrics(58.0, 0.0)
