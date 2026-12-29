from __future__ import annotations

import pytest

from katrain.vision.auto_exposure import BrightnessStats
from katrain.vision.camera import CAMERA_AUTO_EXPOSURE_MANUAL, CAMERA_AUTO_EXPOSURE_ON
from katrain.vision.runtime_exposure import (
    BASELINE_EXPOSURE,
    RUNTIME_CEILING_HOLD_S,
    RUNTIME_ENTER_FRAMES,
    RUNTIME_RELEASE_COOLDOWN_S,
    RUNTIME_STEP_UP_FRAMES,
    RuntimeExposureSuppressor,
)


def _stats(median: float, clip_frac: float = 0.0, shadow_frac: float = 0.0, max_cell_clip_frac: float = 0.0):
    return BrightnessStats(
        median=median,
        clip_frac=clip_frac,
        shadow_frac=shadow_frac,
        max_cell_clip_frac=max_cell_clip_frac,
    )


def test_stays_hardware_ae_in_normal_and_dark_light():
    sup = RuntimeExposureSuppressor()
    for i, median in enumerate((40.0, 80.0, 120.0, 160.0, 195.0, 20.0, 10.0)):
        action = sup.observe(_stats(median=median, clip_frac=0.05, max_cell_clip_frac=0.20), now=float(i))
        assert action.kind == "none"
        assert sup.mode == "hardware_ae"
        assert sup.is_suppressed is False
        assert sup.current_exposure is None


@pytest.mark.parametrize(
    "bright_stats",
    [
        _stats(median=196.0, clip_frac=0.0, max_cell_clip_frac=0.0),
        _stats(median=150.0, clip_frac=0.08, max_cell_clip_frac=0.0),
        _stats(median=150.0, clip_frac=0.01, max_cell_clip_frac=0.30),
    ],
)
def test_enters_suppression_after_three_overexposed_frames(bright_stats):
    sup = RuntimeExposureSuppressor()
    assert sup.observe(bright_stats, now=1.0).kind == "none"
    assert sup.observe(bright_stats, now=2.0).kind == "none"
    action = sup.observe(bright_stats, now=3.0)
    assert action.kind == "set_manual"
    assert action.exposure == 100.0
    assert action.auto_exposure == CAMERA_AUTO_EXPOSURE_MANUAL
    assert sup.mode == "suppressed_manual"
    assert sup.is_suppressed is True
    assert sup.current_exposure == 100.0


def test_steps_down_ladder_and_clamps_to_integer_uvc_bounds():
    sup = RuntimeExposureSuppressor()
    hot = _stats(median=230.0, clip_frac=0.25, max_cell_clip_frac=0.80)
    t = 0.0
    expected_steps = [100.0, 50.0, 20.0, 8.0, 2.0]
    observed_steps = []
    for _ in expected_steps:
        for frame_idx in range(RUNTIME_ENTER_FRAMES):
            t += 0.1
            act = sup.observe(hot, now=t)
            if frame_idx < RUNTIME_ENTER_FRAMES - 1:
                assert act.kind == "none"
            else:
                assert act.kind == "set_manual"
                assert act.exposure == float(round(act.exposure))
                observed_steps.append(act.exposure)
    assert observed_steps == expected_steps
    # Already at min_exposure=2.0: further overexposure must not step below 2.0.
    for _ in range(RUNTIME_ENTER_FRAMES + 2):
        t += 0.1
        assert sup.observe(hot, now=t).kind == "none"
    assert sup.current_exposure == 2.0


def test_single_transient_bright_frame_resets_enter_streak():
    sup = RuntimeExposureSuppressor()
    hot = _stats(median=220.0, clip_frac=0.15, max_cell_clip_frac=0.50)
    ok = _stats(median=140.0, clip_frac=0.0, max_cell_clip_frac=0.0)
    assert sup.observe(hot, now=1.0).kind == "none"
    assert sup.observe(hot, now=2.0).kind == "none"
    assert sup.observe(ok, now=3.0).kind == "none"
    assert sup.observe(hot, now=4.0).kind == "none"
    assert sup.observe(hot, now=5.0).kind == "none"
    assert sup.mode == "hardware_ae"
    assert sup.observe(hot, now=6.0).kind == "set_manual"


def test_ceiling_prevents_oscillation_50_75_under_glare_cell():
    sup = RuntimeExposureSuppressor()
    # Use median=150 with glare cell at 100 -> ambient_at_100=249.0; at 50, median=55 -> ambient=182.6 (> 0.6*249=149.4)
    glare = _stats(median=150.0, clip_frac=0.02, max_cell_clip_frac=0.50)
    dim = _stats(median=55.0, clip_frac=0.0, max_cell_clip_frac=0.0)
    t = 0.0
    for _ in range(RUNTIME_ENTER_FRAMES):
        t += 0.1
        sup.observe(glare, now=t)
    assert sup.current_exposure == 100.0
    for _ in range(RUNTIME_ENTER_FRAMES):
        t += 0.1
        sup.observe(glare, now=t)
    assert sup.current_exposure == 50.0

    # First recovery: midpoint refines once to 75.0 (between 50 and ceiling 100)
    action = None
    for _ in range(RUNTIME_STEP_UP_FRAMES):
        t += 0.1
        action = sup.observe(dim, now=t)
    assert action.kind == "set_manual"
    assert action.exposure == 75.0

    # Glare reappears at 75.0 (same ambient ~248 -> median=112 at exp=75) -> steps back down to 50.0 with ceiling=75.0
    glare_at_75 = _stats(median=112.0, clip_frac=0.02, max_cell_clip_frac=0.50)
    for _ in range(RUNTIME_ENTER_FRAMES):
        t += 0.1
        action = sup.observe(glare_at_75, now=t)
    assert action.kind == "set_manual"
    assert action.exposure == 50.0

    # Subsequent 12 frames at median=55 while now < _ceiling_until must NOT bounce back to >= 75.0
    for _ in range(RUNTIME_STEP_UP_FRAMES + 5):
        t += 0.1
        action = sup.observe(dim, now=t)
        assert action.kind == "none" or (action.exposure is not None and action.exposure < 75.0)
    assert sup.current_exposure < 75.0


def test_scene_darkening_clears_ceiling_immediately():
    sup = RuntimeExposureSuppressor()
    hot = _stats(median=230.0, clip_frac=0.30, max_cell_clip_frac=0.90)
    t = 0.0
    # Step 100 -> 50 -> 20 -> 8 (records ceiling=20.0, _ceiling_ambient = 230 * 166 / 20 = 1909.0)
    for target in (100.0, 50.0, 20.0, 8.0):
        for _ in range(RUNTIME_ENTER_FRAMES):
            t += 0.1
            sup.observe(hot, now=t)
        assert sup.current_exposure == target
    assert sup._ceiling_exposure == 20.0
    assert sup._ceiling_ambient is not None

    # Curtains close dramatically: at exposure=8.0, median=30.0 -> current_ambient = 30*166/8 = 622.5 < 0.6 * 1909
    curtain_closed = _stats(median=30.0, clip_frac=0.0, max_cell_clip_frac=0.0)
    action = None
    for _ in range(RUNTIME_STEP_UP_FRAMES):
        t += 0.1
        action = sup.observe(curtain_closed, now=t)
    assert sup._ceiling_exposure is None
    assert sup._ceiling_until == 0.0
    assert sup._refined_from_ceiling is False
    assert action.kind == "set_manual"
    # Fast x2.5 recovery from 8 -> 20, and ceiling was cleared so next 12 frames pass straight above 20!
    assert action.exposure == 20.0

    curtain_closed_at_20 = _stats(median=50.0, clip_frac=0.0, max_cell_clip_frac=0.0)
    for _ in range(RUNTIME_STEP_UP_FRAMES):
        t += 0.1
        action = sup.observe(curtain_closed_at_20, now=t)
    assert action.kind == "set_manual"
    assert action.exposure > 20.0


def test_normal_room_releases_to_hw_ae_at_exposure_ge_100_when_ambient_le_165():
    sup = RuntimeExposureSuppressor()
    sup.seed_suppressed(100.0)
    # median=95 at exp=100 => ambient_proxy = 95 * 1.66 = 157.7 <= 165.0
    normal_room = _stats(median=95.0, clip_frac=0.0, max_cell_clip_frac=0.0)
    t = 100.0
    for i in range(RUNTIME_STEP_UP_FRAMES):
        t += 0.1
        act = sup.observe(normal_room, now=t)
        if i < RUNTIME_STEP_UP_FRAMES - 1:
            assert act.kind == "none"
        else:
            assert act.kind == "release_auto"
            assert act.auto_exposure == CAMERA_AUTO_EXPOSURE_ON
            assert act.exposure is None
    assert sup.mode == "hardware_ae"
    assert sup.is_suppressed is False
    assert sup.current_exposure is None


def test_release_cooldown_gates_only_release_never_suppression_entry():
    sup = RuntimeExposureSuppressor()
    sup.seed_suppressed(100.0)
    normal_room = _stats(median=95.0, clip_frac=0.0, max_cell_clip_frac=0.0)
    t = 100.0
    for _ in range(RUNTIME_STEP_UP_FRAMES):
        t += 0.1
        act = sup.observe(normal_room, now=t)
    assert act.kind == "release_auto"
    release_t = t

    # Immediately after release (within 30s cooldown), glare/blowout MUST re-enter in 3 frames!
    glare = _stats(median=160.0, clip_frac=0.01, max_cell_clip_frac=0.35)
    for _ in range(RUNTIME_ENTER_FRAMES):
        t += 0.1
        act = sup.observe(glare, now=t)
    assert act.kind == "set_manual"
    assert act.exposure == 100.0
    assert sup._ceiling_exposure == BASELINE_EXPOSURE

    # While still inside RUNTIME_RELEASE_COOLDOWN_S, normal room frames must NOT emit release_auto yet.
    for _ in range(RUNTIME_STEP_UP_FRAMES + 3):
        t += 0.1
        act = sup.observe(normal_room, now=t)
        assert act.kind != "release_auto"

    # After cooldown and ceiling hold expire, release_auto succeeds.
    t = release_t + max(RUNTIME_RELEASE_COOLDOWN_S, RUNTIME_CEILING_HOLD_S) + 1.0
    post_actions = []
    for _ in range(RUNTIME_STEP_UP_FRAMES):
        t += 0.1
        post_actions.append(sup.observe(normal_room, now=t))
    assert any(a.kind == "release_auto" for a in post_actions)
    assert sup.mode == "hardware_ae"


def test_severe_dark_accelerates_recovery():
    sup = RuntimeExposureSuppressor()
    sup.seed_suppressed(20.0)
    very_dark = _stats(median=20.0, clip_frac=0.0, max_cell_clip_frac=0.0)
    t = 10.0
    action = None
    for _ in range(RUNTIME_STEP_UP_FRAMES):
        t += 0.1
        action = sup.observe(very_dark, now=t)
    assert action.kind == "set_manual"
    assert action.exposure == 50.0  # 20.0 * 2.5


def test_seed_suppressed_and_mark_controls_ineffective_latch():
    sup = RuntimeExposureSuppressor()
    sup.seed_suppressed(50.4)
    assert sup.mode == "suppressed_manual"
    assert sup.is_suppressed is True
    assert sup.current_exposure == 50.0

    sup.mark_controls_ineffective()
    assert sup.inactive_latched is True
    assert sup.mode == "hardware_ae"
    assert sup.current_exposure is None

    hot = _stats(median=240.0, clip_frac=0.50, max_cell_clip_frac=0.90)
    for i in range(10):
        assert sup.observe(hot, now=float(i)).kind == "none"

    sup.reset()
    assert sup.inactive_latched is False
    assert sup.mode == "hardware_ae"
