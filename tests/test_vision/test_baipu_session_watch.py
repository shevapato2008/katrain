import importlib.util
from pathlib import Path
import sys

import numpy as np

from katrain.core.baipu import build_steps_from_sgf, next_placement_index

_TOOL_PATH = Path(__file__).resolve().parents[2] / "katrain" / "vision" / "tools" / "baipu_session_watch.py"
_SPEC = importlib.util.spec_from_file_location("baipu_session_watch", _TOOL_PATH)
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["baipu_session_watch"] = mod
_SPEC.loader.exec_module(mod)


def test_find_game_prefers_unique_baipu_tab():
    tabs = [
        {"type": "page", "url": "http://127.0.0.1:8081/kiosk/kifu/179399/replay"},
        {"type": "page", "url": "http://127.0.0.1:8081/kiosk/baipu/session/kifu_179399?history=abc"},
        {"type": "background_page", "url": "http://127.0.0.1:8081/kiosk/baipu/session/kifu_999999"},
    ]
    assert mod.find_game(tabs, 8081) == 179399
    assert (
        mod.find_game(
            [{"type": "page", "url": "http://127.0.0.1:8081/kiosk/kifu/179399/replay"}],
            8081,
        )
        is None
    )
    assert (
        mod.find_game(
            [
                {"type": "page", "url": "http://127.0.0.1:8081/kiosk/baipu/session/kifu_1"},
                {"type": "page", "url": "http://127.0.0.1:8081/kiosk/baipu/session/kifu_2"},
            ],
            8081,
        )
        is None
    )


def test_guidance_ready_for_capture():
    snap = {"points": [{"row": 3, "col": 15, "color": "black"}], "shown_revision": 42}
    assert mod.guidance_ready_for_capture((3, 15), snap, 41, 0.2) is True
    assert mod.guidance_ready_for_capture((3, 15), snap, 42, 0.2) is False
    assert mod.guidance_ready_for_capture((3, 15), None, 41, 5.9) is False
    assert mod.guidance_ready_for_capture((3, 15), None, 41, 6.0) is True
    assert mod.guidance_ready_for_capture(None, {"points": [], "shown_revision": 43}, 42, 0.1) is True


def test_step_and_snapshot_signatures():
    assert mod.step_guidance_signature({"row": 2, "col": 4, "color": "B"}) == (2, 4, "black")
    assert mod.step_guidance_signature({"row": 15, "col": 3, "color": "W"}) == (15, 3, "white")
    assert mod.step_guidance_signature({"row": None, "col": None, "color": "B"}) is None
    assert mod.extract_single_guidance_signature({"points": [{"row": 2, "col": 4, "color": "black"}]}) == (
        2,
        4,
        "black",
    )
    assert mod.extract_single_guidance_signature({"points": [{"row": 2, "col": 4, "color": "remove"}]}) is None
    assert mod.extract_single_guidance_signature({"points": [{"row": 2, "col": 4, "color": "hint_orange"}]}) is None
    assert (
        mod.extract_single_guidance_signature(
            {
                "points": [
                    {"row": 2, "col": 4, "color": "black"},
                    {"row": 3, "col": 3, "color": "hint_orange"},
                ]
            }
        )
        is None
    )


def test_match_guidance_state_exact_skip_filters_and_final():
    # Build 20-move SGF where move index 14 (row 2, col 4, B = ee) later repeats after >= 15 moves.
    Filler = (
        ";B[aa];W[bb];B[cc];W[dd];B[ff];W[gg];B[hh];W[ii]"
        ";B[jj];W[kk];B[ll];W[mm];B[nn];W[oo];B[ee];W[pp]"
        ";B[qq];W[rr];B[ss];W[ab];B[ac];W[ad];B[ae];W[af]"
        ";B[ag];W[ah];B[ai];W[aj];B[ak];W[al];B[am];W[an]"
        ";B[ao];W[ap];B[aq];W[ar];B[as];W[ee]"
    )
    sgf = f"(;GM[1]FF[4]SZ[19]{Filler})"
    steps = build_steps_from_sgf(sgf)["steps"]

    completed = 1
    guided = next_placement_index(steps, completed)
    assert guided == 2

    # Exact next step
    sig_guided = mod.step_guidance_signature(steps[guided])
    snap_exact = {
        "points": [{"row": sig_guided[0], "col": sig_guided[1], "color": sig_guided[2]}],
        "shown_revision": 10,
    }
    assert mod.match_guidance_state(steps, completed, guided, snap_exact, -1) == (1, 2)

    # Catch-up skip to index 14 (row 4, col 4, black); future step 37 is white so distinct, verify also with same color:
    sgf_same_color = (
        "(;GM[1]FF[4]SZ[19];B[aa];W[bb];B[cc];W[dd];B[ff];W[gg];B[hh];W[ii]"
        ";B[jj];W[kk];B[ll];W[mm];B[nn];W[oo];B[ec];W[pp]"
        ";B[qq];W[rr];B[ss];W[ab];B[ac];W[ad];B[ae];W[af]"
        ";B[ag];W[ah];B[ai];W[aj];B[ak];W[al];B[am];W[an]"
        ";B[ao];W[ap];B[ec];W[ar])"
    )
    steps2 = build_steps_from_sgf(sgf_same_color)["steps"]
    assert mod.step_guidance_signature(steps2[14]) == (2, 4, "black")
    assert mod.step_guidance_signature(steps2[34]) == (2, 4, "black")
    snap_skip = {"points": [{"row": 2, "col": 4, "color": "black"}], "shown_revision": 1267}
    assert mod.match_guidance_state(steps2, 1, 2, snap_skip, -1) == (13, 14)

    # Reject removal, hint, stale revision, backward undo
    assert (
        mod.match_guidance_state(
            steps2,
            1,
            2,
            {"points": [{"row": 2, "col": 4, "color": "remove"}], "shown_revision": 1268},
            1267,
        )
        is None
    )
    assert (
        mod.match_guidance_state(
            steps2,
            1,
            2,
            {"points": [{"row": 2, "col": 4, "color": "hint_orange"}], "shown_revision": 1268},
            1267,
        )
        is None
    )
    assert mod.match_guidance_state(steps2, 1, 2, snap_skip, 1267) is None
    assert (
        mod.match_guidance_state(
            steps2,
            10,
            11,
            {"points": [{"row": 1, "col": 1, "color": "white"}], "shown_revision": 1300},
            1299,
        )
        is None
    )

    # Final move requires sustained dark guidance
    last_completed = len(steps2) - 1
    snap_clear = {"points": [], "shown_revision": 2000}
    assert mod.match_guidance_state(steps2, last_completed, None, snap_clear, 1999, clear_elapsed_s=1.0) is None
    assert mod.match_guidance_state(steps2, last_completed, None, snap_clear, 1999, clear_elapsed_s=2.1) == (
        last_completed,
        None,
    )


def test_board_roi_still():
    roi_mask = np.zeros((270, 480), dtype=bool)
    roi_mask[20:250, 40:440] = True
    base = np.full((270, 480), 120, dtype=np.int16)
    noisy = base.copy()
    noisy[100:105, 100:105] = 160
    hand = base.copy()
    hand[100:130, 100:130] = 200
    assert mod.board_roi_still(None, base, roi_mask) is False
    assert mod.board_roi_still(base, base, roi_mask) is True
    assert mod.board_roi_still(base, noisy, roi_mask) is True
    assert mod.board_roi_still(base, hand, roi_mask) is False
