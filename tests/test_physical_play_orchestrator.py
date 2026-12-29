"""Orchestrator: game state + observed board -> LED writes, catch-up gate, reminder."""

import asyncio
import copy
import json
import os
import time

import numpy as np
import pytest

from katrain.web.core.physical_play import BLACK, WHITE, PhysicalPlayConfig
from katrain.web.core.physical_play_orchestrator import PhysicalPlayOrchestrator


def test_pvp_lobby_guides_opponent_stones_even_when_both_seats_are_human():
    state = {
        "game_type": "pvp_lobby",
        "platform_my_color": "W",
        "players_info": {"B": {"player_type": "human"}, "W": {"player_type": "human"}},
    }
    assert PhysicalPlayOrchestrator._guided_colors_from_state(state) == {1}


def test_remote_pvp_outage_pauses_detection_until_authoritative_state_returns():
    orch, led, vision, _ = _orch()
    orch.on_game_state(state([]))

    orch.enter_remote_disconnected()
    assert vision.paused is True
    assert orch.board_caught_up is False
    assert led.calls[-1] == ("clear",)

    orch.on_game_state({**state([]), "game_type": "pvp_lobby", "platform_my_color": "B"})
    assert vision.paused is False


# Task 1 contract fixture: a real engine-game get_state() dump (both players marked
# "human"; platform_engine_color:"W" is the only signal that W is the remote Golaxy AI).
ENGINE_GAME_STATE_FIXTURE_PATH = os.path.join(
    os.path.dirname(__file__),
    "..",
    "katrain",
    "web",
    "ui",
    "src",
    "kiosk",
    "__tests__",
    "fixtures",
    "engine_game_state.json",
)


def _load_engine_game_state_fixture():
    with open(ENGINE_GAME_STATE_FIXTURE_PATH, encoding="utf-8") as f:
        return json.load(f)


class FakeLed:
    def __init__(self):
        self.calls = []

    def set_points(self, points, *, strict=False):
        self.calls.append(("set_points", points))
        return {"ok": True}

    def set_rgb_points(self, points, *, strict=False):
        self.calls.append(("set_rgb_points", points))
        return {"ok": True}

    def clear(self, *, strict=False):
        self.calls.append(("clear",))
        return {"ok": True}


class FakeVision:
    def __init__(self):
        self.detected = np.zeros((19, 19), dtype=int).tolist()
        self.expected_pushes = []
        self.expected_node_ids = []
        self.paused = False
        self.lit = []
        self.calls = []  # ordered ("pause"|"resume") sequence — dup-call detector
        self.reset_sync_calls = []  # Task 8: resync() call tracker
        self.last_motion_at = None
        self.game_over = False

    def set_game_over(self, ended, *, source=None):
        self.game_over = ended

    def get_detected_board(self):
        return self.detected

    def set_expected_from_stones(self, stones, board_size=19, *, expected_node_id=None):
        self.expected_pushes.append(stones)
        self.expected_node_ids.append(expected_node_id)

    def pause_detection(self):
        self.paused = True
        self.calls.append("pause")

    def resume_detection(self):
        self.paused = False
        self.calls.append("resume")

    def set_lit_points(self, points, *, mask_points=None):
        self.lit = points
        self.mask_points = list(points) if mask_points is None else list(mask_points)

    def reset_sync(self, expected=None):
        self.reset_sync_calls.append(expected)


class FakeManager:
    def __init__(self):
        self.broadcasts = []

    def broadcast_to_session(self, sid, payload):
        self.broadcasts.append((sid, payload))


def state(stones, end_result=None, current_node_id=1001):
    return {
        "stones": stones,
        "board_size": [19, 19],
        "end_result": end_result,
        "current_node_id": current_node_id,
    }


def _orch(clock=lambda: 0.0, **cfg):
    led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
    orch = PhysicalPlayOrchestrator(
        config=PhysicalPlayConfig(**cfg),
        led=led,
        vision=vision,
        session_manager=mgr,
        touch_led_activity=lambda: None,
        clock=clock,
    )
    orch._session_id = "s1"  # bypass on_bind (needs a running loop + real session)
    return orch, led, vision, mgr


class TestTick:
    def test_ai_stone_lights_then_clears_when_placed(self):
        orch, led, vision, _ = _orch()
        orch.on_game_state(state([["B", [3, 15], None, 1]]))  # GTP y=15 -> row 3
        orch._tick_once()
        assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "black"}])
        assert orch.board_caught_up is False
        vision.detected[3][3] = 1  # 用户替 AI 摆好
        orch._tick_once()
        assert led.calls[-1] == ("clear",)
        assert orch.board_caught_up is True

    def test_no_led_rewrite_when_plan_unchanged(self):
        orch, led, vision, _ = _orch()
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()
        n = len(led.calls)
        orch._tick_once()
        assert len(led.calls) == n  # 去重：不重复写串口

    def test_game_end_clears_lamps(self):
        orch, led, vision, _ = _orch()
        orch.on_game_state(state([["B", [3, 15], None, 1]], end_result="W+R"))
        orch._tick_once()
        assert led.calls[-1] == ("clear",)

    def test_expected_pushed_to_vision_on_every_state(self):
        orch, _, vision, _ = _orch()
        orch.on_game_state(state([["B", [3, 15], None, 1]], current_node_id=77))
        assert len(vision.expected_pushes) == 1  # AI 落子后立即 force_sync 基线
        assert vision.expected_node_ids == [77]


class TestReminder:
    def test_reminder_then_escalation(self):
        now = [0.0]
        orch, _, vision, mgr = _orch(clock=lambda: now[0], reminder_after_s=30.0, escalate_after_s=120.0)
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()  # behind since t=0（首 tick 只记时，不广播）
        now[0] = 31.0
        orch._tick_once()
        assert [b[1]["data"]["kind"] for b in mgr.broadcasts] == ["reminder"]
        assert mgr.broadcasts[0][1]["data"]["to_place"] == [[3, 3]]
        now[0] = 121.0
        orch._tick_once()  # 评审 B 逃生舱：升级为对话框
        assert [b[1]["data"]["kind"] for b in mgr.broadcasts] == ["reminder", "escalation"]
        now[0] = 122.0
        orch._tick_once()
        assert len(mgr.broadcasts) == 2  # 各档只发一次

    def test_counters_reset_when_caught_up(self):
        now = [0.0]
        orch, _, vision, mgr = _orch(clock=lambda: now[0])
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()
        vision.detected[3][3] = 1
        now[0] = 40.0
        orch._tick_once()  # 追平 → 计时器/已发标志复位
        assert mgr.broadcasts == []


class TestPauseDrive:
    """Q4 重设计：盘面未追平 → 暂停 worker 落子确认；追平 → 恢复（编排器唯一 owner）。"""

    def test_detection_paused_while_behind_resumed_when_caught_up(self):
        orch, _, vision, _ = _orch()
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()  # AI 子未摆 → 暂停确认
        assert vision.paused is True
        vision.detected[3][3] = 1
        orch._tick_once()  # 追平 → 恢复
        assert vision.paused is False


class TestLedReassert:
    """评审 A：非空灯态周期重申，击穿 300s 失效保护 + 从手动清灯恢复。"""

    def test_lamps_reasserted_before_idle_failsafe(self):
        now = [0.0]
        orch, led, vision, _ = _orch(clock=lambda: now[0], led_reassert_interval_s=240.0)
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()
        assert len([c for c in led.calls if c[0] == "set_points"]) == 1
        now[0] = 100.0
        orch._tick_once()  # 未到间隔：去重生效，不重发
        assert len([c for c in led.calls if c[0] == "set_points"]) == 1
        now[0] = 241.0
        orch._tick_once()  # 重申：同一批次再发（并盖活动戳）
        assert len([c for c in led.calls if c[0] == "set_points"]) == 2


class TestHint:
    def test_board_motion_ends_hint_without_waiting_for_timeout(self):
        orch, led, vision, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, hint_timeout_s=30.0)

        async def run():
            vision.last_motion_at = time.monotonic() - 1  # pre-hint motion is irrelevant
            orch.show_hint([(3, 3)])
            await asyncio.sleep(0.03)
            assert vision.paused is True
            vision.last_motion_at = time.monotonic()  # the hand enters the board
            await asyncio.sleep(0.03)
            assert vision.paused is False
            assert vision.lit == []
            assert led.calls[-1] == ("clear",)
            assert "hint" not in orch._pause_reasons

        asyncio.run(run())

    def test_replaced_hint_survives_cancelled_previous_blink(self):
        orch, _, vision, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, hint_timeout_s=30.0)

        async def run():
            orch.show_hint([(3, 3)])
            await asyncio.sleep(0)
            orch.show_hint([(15, 15)])
            await asyncio.sleep(0)
            assert vision.paused is True
            assert vision.lit == [(15, 15)]
            assert "hint" in orch._pause_reasons
            orch.dismiss_hint()

        asyncio.run(run())

    def test_show_hint_suspends_and_blinks_then_restores(self):
        # 真实时钟：blink 的 deadline 用注入 clock 判定，固定 0.0 的假钟永不超时
        orch, led, vision, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, hint_timeout_s=0.05)

        async def run():
            orch.show_hint([(3, 3), (15, 15), (9, 9)])
            assert vision.paused is True
            await asyncio.sleep(0.15)  # 超时自然结束

        asyncio.run(run())
        assert vision.paused is False  # 检测恢复
        rgb_calls = [c for c in led.calls if c[0] == "set_rgb_points"]
        assert rgb_calls and [p["rgb"] for p in rgb_calls[0][1]] == [
            (255, 48, 48),
            (255, 200, 0),
            (40, 220, 100),
        ]

    def test_dismiss_hint_restores_immediately(self):
        orch, led, vision, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, hint_timeout_s=10.0)

        async def run():
            orch.show_hint([(3, 3)])
            await asyncio.sleep(0.03)
            orch.dismiss_hint()
            assert vision.paused is False
            assert vision.lit == []
            assert led.calls[-1] == ("clear",)

        asyncio.run(run())


class TestAttention:
    def test_violet_blink_masks_vision_without_pausing_and_restores_guidance(self):
        orch, led, vision, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, attention_timeout_s=0.06)
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()
        assert vision.lit == [(3, 3)]
        vision.calls.clear()

        async def run():
            orch.show_attention([(4, 5)], source="vision")
            assert vision.lit == [(4, 5)]
            assert vision.mask_points == []
            assert vision.calls == []
            await asyncio.sleep(0.01)
            assert ("set_rgb_points", [{"row": 4, "col": 5, "rgb": (160, 64, 255)}]) in led.calls
            await asyncio.sleep(0.10)

        asyncio.run(run())
        assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "black"}])
        assert vision.lit == [(3, 3)]
        assert vision.mask_points == [(3, 3)]
        assert vision.calls == []

    def test_same_issue_does_not_restart_until_source_clears(self):
        orch, led, vision, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, attention_timeout_s=0.04)

        async def run():
            orch.show_attention([(18, 4), (4, 5)], source="vision")
            first_task = orch._attention_task
            orch.show_attention([(4, 5), (18, 4)], source="vision")
            assert orch._attention_task is first_task
            await asyncio.sleep(0.07)
            assert orch._attention_task is None
            writes = len([call for call in led.calls if call[0] == "set_rgb_points"])
            orch.show_attention([(4, 5), (18, 4)], source="vision")
            assert orch._attention_task is None
            assert len([call for call in led.calls if call[0] == "set_rgb_points"]) == writes
            orch.clear_attention("vision")
            orch.show_attention([(4, 5), (18, 4)], source="vision")
            assert orch._attention_task is not None
            orch.on_unbind()
            assert vision.lit == []

        asyncio.run(run())

    def test_board_motion_dismisses_attention_early(self):
        orch, _, vision, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, attention_timeout_s=30.0)

        async def run():
            orch.show_attention([(4, 5)], source="judge")
            await asyncio.sleep(0.02)
            vision.last_motion_at = time.monotonic()
            await asyncio.sleep(0.03)
            assert orch._attention_task is None
            assert vision.lit == []

        asyncio.run(run())

    def test_new_judge_tap_repeats_the_same_point_hint(self):
        orch, led, _, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, attention_timeout_s=0.04)

        async def run():
            orch.show_attention([(4, 5)], source="judge")
            await asyncio.sleep(0.07)
            first_writes = len([call for call in led.calls if call[0] == "set_rgb_points"])
            orch.show_attention([(4, 5)], source="judge")
            await asyncio.sleep(0.02)
            assert len([call for call in led.calls if call[0] == "set_rgb_points"]) > first_writes
            orch.on_unbind()

        asyncio.run(run())

    def test_active_attention_owns_lamps_and_unbind_blanks_without_restoring_old_guidance(self):
        orch, led, vision, _ = _orch(clock=time.monotonic, hint_blink_period_s=0.02, attention_timeout_s=30.0)
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()

        async def run():
            orch.show_attention([(4, 5)], source="vision")
            await asyncio.sleep(0.01)
            before = len(led.calls)
            orch._tick_once()
            assert len(led.calls) == before
            orch.on_unbind()
            assert not any(call[0] == "set_points" for call in led.calls[before:])
            assert led.calls[-1] == ("clear",)
            assert vision.lit == []

        asyncio.run(run())


class TestPauseReasonsMatrix:
    """M2: self._pause_reasons (set) replaces the _suspended/_hint_active shared
    booleans. Task 7 (engine_error) isn't built yet, so these tests poke the
    internal _add_pause_reason/_remove_pause_reason API directly as a stand-in.
    Contract asserted here: detection pause = ANY reason present; tick suspension
    (orch._suspended) = any reason OTHER than pure "lag" (lag alone must never stop
    the tick -- the tick is what re-evaluates catch-up and clears the lag reason)."""

    def test_hint_then_engine_error_dismiss_hint_still_paused(self):
        orch, _, vision, _ = _orch(clock=time.monotonic, hint_timeout_s=10.0)

        async def run():
            orch.show_hint([(3, 3)])
            assert vision.paused is True
            assert orch._suspended is True
            orch._add_pause_reason("engine_error")  # Task 7 stand-in
            orch.dismiss_hint()
            assert "hint" not in orch._pause_reasons
            assert vision.paused is True  # engine_error keeps detection paused
            assert orch._suspended is True  # ... and keeps the tick suspended too

        asyncio.run(run())
        assert vision.calls == ["pause"]  # hint->error handoff must not re-pause/resume

    def test_engine_error_then_hint_show_dismiss_error_persists(self):
        orch, _, vision, _ = _orch(clock=time.monotonic, hint_timeout_s=10.0)
        orch._add_pause_reason("engine_error")
        assert vision.paused is True

        async def run():
            orch.show_hint([(3, 3)])
            assert vision.paused is True
            orch.dismiss_hint()
            assert vision.paused is True  # error still set
            assert orch._suspended is True

        asyncio.run(run())
        assert vision.calls == ["pause"]  # no duplicate calls across the hint show/dismiss

    def test_lag_alone_pauses_detection_but_not_tick(self):
        orch, _, vision, _ = _orch()
        orch._add_pause_reason("lag")
        assert vision.paused is True
        assert orch._suspended is False  # tick keeps running so it can clear the lag itself
        assert vision.calls == ["pause"]

    def test_lag_plus_hint_suspends_tick_then_hint_dismiss_leaves_lag_pause(self):
        orch, _, vision, _ = _orch(clock=time.monotonic, hint_timeout_s=10.0)
        orch._add_pause_reason("lag")
        assert orch._suspended is False

        async def run():
            orch.show_hint([(3, 3)])
            assert orch._suspended is True  # hint suspends the tick on top of lag
            assert vision.paused is True
            orch.dismiss_hint()
            assert orch._suspended is False  # lag alone no longer suspends the tick
            assert vision.paused is True  # but detection stays paused: lag persists

        asyncio.run(run())
        assert vision.calls == ["pause"]  # lag's initial pause is never re-sent/duplicated

    def test_on_unbind_clears_all_reasons_and_resumes(self):
        orch, _, vision, _ = _orch()
        orch._add_pause_reason("lag")
        orch._add_pause_reason("engine_error")
        assert vision.paused is True
        orch.on_unbind()
        assert orch._pause_reasons == set()
        assert orch._suspended is False
        assert vision.paused is False
        assert vision.calls == ["pause", "resume"]  # exactly one resume, no duplicates

    def test_idempotent_add_remove_do_not_duplicate_ipc_calls(self):
        orch, _, vision, _ = _orch()
        orch._add_pause_reason("lag")
        orch._add_pause_reason("lag")  # already present: no-op
        assert vision.calls == ["pause"]
        orch._remove_pause_reason("lag")
        orch._remove_pause_reason("lag")  # already absent: no-op
        assert vision.calls == ["pause", "resume"]


class TestEngineErrorPauseReason:
    """Task 7 (B5/M1/M4): enter_engine_error/clear_engine_error are the orchestrator's
    half of the recovery hand-off -- the poller calls enter_engine_error once an
    engine_recovery episode trips its threshold, so detection stays paused (no more
    ConfirmedMove) until the frontend dismisses (Task 8/9)."""

    def test_enter_engine_error_adds_pause_reason_and_stores_context(self):
        orch, _, vision, _ = _orch()
        orch.enter_engine_error((3, 3), "tok-123")
        assert PhysicalPlayOrchestrator.PAUSE_REASON_ENGINE_ERROR in orch._pause_reasons
        assert vision.paused is True
        assert orch._suspended is True  # engine_error suspends the tick too, like hint
        assert vision.calls == ["pause"]

    def test_clear_engine_error_removes_pause_reason(self):
        orch, _, vision, _ = _orch()
        orch.enter_engine_error((3, 3), "tok-123")
        orch.clear_engine_error()
        assert PhysicalPlayOrchestrator.PAUSE_REASON_ENGINE_ERROR not in orch._pause_reasons
        assert vision.paused is False
        assert orch._suspended is False
        assert vision.calls == ["pause", "resume"]

    def test_engine_error_coexists_with_lag_like_hint(self):
        orch, _, vision, _ = _orch()
        orch._add_pause_reason("lag")
        orch.enter_engine_error((3, 3), "tok-123")
        orch.clear_engine_error()
        assert orch._suspended is False  # tick resumes (lag alone doesn't suspend it)
        assert vision.paused is True  # but detection stays paused: lag persists
        assert vision.calls == ["pause"]  # single pause call, no duplicate

    def test_on_unbind_clears_engine_error_too(self):
        orch, _, vision, _ = _orch()
        orch.enter_engine_error((3, 3), "tok-123")
        orch.on_unbind()
        assert orch._pause_reasons == set()
        assert vision.paused is False

    def test_idempotent_enter_and_clear(self):
        orch, _, vision, _ = _orch()
        orch.enter_engine_error((3, 3), "tok-123")
        orch.enter_engine_error((3, 3), "tok-123")  # no-op re-add
        assert vision.calls == ["pause"]
        orch.clear_engine_error()
        orch.clear_engine_error()  # no-op re-remove
        assert vision.calls == ["pause", "resume"]


class FakeKatrainForBind:
    def __init__(self, state):
        self.update_state_callback = None
        self._state = state

    def get_state(self):
        return self._state


class FakeSessionForBind:
    def __init__(self, state):
        self.katrain = FakeKatrainForBind(state)


class TestBindLifecycle:
    def test_on_bind_wraps_chains_seeds_starts_then_unbind_restores_and_shutdown(self):
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=lambda: 0.0,
        )
        orig_calls = []
        st = state([["B", [3, 15], None, 1]])

        async def run():
            sess = FakeSessionForBind(st)
            sess.katrain.update_state_callback = lambda s: orig_calls.append(s)
            orch.on_bind("s1", sess)
            wrapped = sess.katrain.update_state_callback
            assert wrapped is not None
            assert len(vision.expected_pushes) == 1  # on_bind seeded expected board
            assert orch._task is not None and not orch._task.done()  # tick loop started
            new_st = state([["B", [3, 15], None, 1], ["W", [4, 15], None, 2]])
            wrapped(new_st)
            assert orig_calls[-1] is new_st  # original callback chained first
            assert len(vision.expected_pushes) == 2  # orchestrator.on_game_state pushed
            orch.on_bind("s1", sess)  # idempotent for same session
            assert sess.katrain.update_state_callback is wrapped
            orch.on_unbind()  # restores original callback
            assert sess.katrain.update_state_callback is not wrapped
            await orch.shutdown()
            assert orch._task is None

        asyncio.run(run())


class TestGuidanceContextExtraction:
    """AI 颜色 + 让子格从 game_update state 中提取（改动 1 的输入侧）。"""

    def test_guided_colors_human_black_vs_ai_white(self):
        state = {
            "players_info": {
                "B": {"player_type": "player:human"},
                "W": {"player_type": "player:ai"},
            }
        }
        assert PhysicalPlayOrchestrator._guided_colors_from_state(state) == {2}  # WHITE only

    def test_guided_colors_both_human_empty_set(self):
        state = {
            "players_info": {
                "B": {"player_type": "player:human"},
                "W": {"player_type": "player:human"},
            }
        }
        assert PhysicalPlayOrchestrator._guided_colors_from_state(state) == set()

    def test_guided_colors_missing_players_info_returns_none(self):
        assert PhysicalPlayOrchestrator._guided_colors_from_state({}) is None  # legacy guide-all

    def test_guided_colors_platform_engine_color_white_from_contract_fixture(self):
        # Task 1 contract fixture: real engine-game state, both players "human",
        # platform_engine_color:"W" is the only marker that W is the remote Golaxy AI.
        state = _load_engine_game_state_fixture()
        assert state["platform_engine_color"] == "W"
        assert PhysicalPlayOrchestrator._guided_colors_from_state(state) == {WHITE}

    def test_guided_colors_platform_engine_color_black(self):
        state = _load_engine_game_state_fixture()
        state["platform_engine_color"] = "B"
        assert PhysicalPlayOrchestrator._guided_colors_from_state(state) == {BLACK}

    def test_guided_colors_platform_engine_color_none_no_regression(self):
        # Field present but None (local pvp / remote-platform games without an engine
        # seat) must fall back to the existing player_type-only behavior: both human ->
        # empty set, NOT guide-all.
        state = _load_engine_game_state_fixture()
        state["platform_engine_color"] = None
        assert PhysicalPlayOrchestrator._guided_colors_from_state(state) == set()

    def test_guided_colors_platform_engine_color_absent_no_regression(self):
        # Field absent entirely (older state / non-engine platform) must not regress
        # the existing player_type-only behavior either.
        state = _load_engine_game_state_fixture()
        del state["platform_engine_color"]
        assert PhysicalPlayOrchestrator._guided_colors_from_state(state) == set()

    def test_guided_colors_player_ai_branch_unaffected_by_engine_color(self):
        # player:ai still guides regardless of platform_engine_color (which is None for
        # local AI games) -- no regression to the pre-existing branch.
        state = {
            "players_info": {
                "B": {"player_type": "player:human"},
                "W": {"player_type": "player:ai"},
            },
            "platform_engine_color": None,
        }
        assert PhysicalPlayOrchestrator._guided_colors_from_state(state) == {WHITE}

    def test_setup_cells_from_root_stones(self):
        # stones entry: [player, [col, gtp_row], score_loss, move_number]; move_number None = 让子/AB
        state = {
            "stones": [
                ["B", [3, 15], None, None],  # handicap stone, gtp_row 15 -> vision row 3
                ["B", [15, 3], None, None],  # handicap stone
                ["W", [16, 16], 0.5, 1],  # played move -> excluded
            ]
        }
        cells = PhysicalPlayOrchestrator._setup_cells_from_state(state, 19)
        assert cells == {(3, 3), (15, 15)}

    def test_setup_cells_empty_for_no_stones(self):
        assert PhysicalPlayOrchestrator._setup_cells_from_state({}, 19) == set()


class TestLitPointsIncludeAllLamps:
    """遮蔽语义在 board_state（只挡新增、不逐已有子）；orchestrator 上报完整点集，
    这样拿走棋子后蓝灯裸照空格的眩光仍然被挡住，不会变成幻影子。"""

    def test_all_lamp_points_sent_as_lit(self):
        orch, led, vision, mgr = _orch()
        orch._apply_points(
            [
                {"row": 3, "col": 3, "color": "black"},
                {"row": 5, "col": 5, "color": "remove"},
            ]
        )
        assert vision.lit == [(3, 3), (5, 5)]


class TestEngineGameGuidance:
    """Integration smoke (G1): an engine game (Golaxy AI plays via platform_engine_color,
    both players_info marked human) must guide the AI's color exactly like a local
    player:ai opponent would — closing the gap where engine moves got no lamp."""

    def test_engine_ai_white_move_gets_white_lamp(self):
        orch, led, vision, _ = _orch()
        fixture = _load_engine_game_state_fixture()
        assert fixture["platform_engine_color"] == "W"
        st = copy.deepcopy(fixture)
        st["stones"] = [["W", [3, 15], None, 1]]  # GTP y=15 -> vision row 3, col 3
        orch.on_game_state(st)
        # Physical board still lacks the stone (vision.detected stays all zeros).
        orch._tick_once()
        assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "white"}])
        assert orch.board_caught_up is False


class TestAwaitingRemoval:
    """Task 8 (B4/M5/D8): cancel hands the orchestrator off from engine_error into
    awaiting_removal — detection stays paused, but the tick loop keeps running a
    NARROW board-equality check (not the full LED reconciliation) each tick, guiding
    removal of the failed-move's PHYSICAL stone via a blue 'remove' lamp until the
    observed board matches the digital board (with the target cell empty) for N
    consecutive stable ticks.

    Coordinates passed to enter_awaiting_removal are GTP/board space (col, row0=bottom)
    — same convention as the engine_recovery episode / physical_engine_error broadcast
    — and are converted to vision-grid (row0=top) internally, matching
    _setup_cells_from_state's `(board_size - 1 - gtp_row, col)` flip."""

    def test_enter_awaiting_removal_replaces_engine_error_reason(self):
        orch, _, vision, _ = _orch()
        orch.enter_engine_error((3, 15), "tok-123")
        assert vision.calls == ["pause"]
        orch.enter_awaiting_removal((3, 15))
        assert PhysicalPlayOrchestrator.PAUSE_REASON_ENGINE_ERROR not in orch._pause_reasons
        assert PhysicalPlayOrchestrator.PAUSE_REASON_AWAITING_REMOVAL in orch._pause_reasons
        assert orch._suspended is True
        assert vision.paused is True
        assert vision.calls == ["pause"]  # no resume/re-pause blip during the handoff

    def test_target_cell_still_occupied_never_resolves(self):
        orch, _, vision, mgr = _orch()
        orch.on_game_state(state([]))  # move never landed digitally
        orch.enter_awaiting_removal((3, 15))  # GTP (col=3,row=15) -> vision (3,3)
        vision.detected[3][3] = 1  # the failed stone is still sitting there
        for _ in range(10):
            orch._tick_awaiting_removal()
        assert vision.reset_sync_calls == []
        assert PhysicalPlayOrchestrator.PAUSE_REASON_AWAITING_REMOVAL in orch._pause_reasons
        assert mgr.broadcasts == []  # no premature "resolved"
        # guided via the blue remove lamp while still occupied
        assert led_calls_for(orch) == [{"row": 3, "col": 3, "color": "remove"}]

    def test_wrong_cell_emptied_never_resolves(self):
        """A DIFFERENT stone missing from the board (拿错子) — target cell is
        correctly empty, but the overall board no longer matches digital, so the
        stability gate must still hold. Digital: BLACK at vision (5,5) (GTP col=5,
        row=13), WHITE at vision (8,10) (GTP col=10, row=10); target (3,3) has no
        digital stone (the failed engine move never landed)."""
        orch, _, vision, mgr = _orch()
        orch.on_game_state(state([["B", [5, 13], None, 1], ["W", [10, 10], None, 2]]))
        orch.enter_awaiting_removal((3, 15))  # target: vision (3,3), correctly empty
        vision.detected[8][10] = 2  # WHITE present as expected
        vision.detected[5][5] = 0  # BLACK wrongly removed (拿错子) -- should be 1
        for _ in range(10):
            orch._tick_awaiting_removal()
        assert vision.reset_sync_calls == []
        assert mgr.broadcasts == []

    def test_removed_then_replaced_resets_stability(self):
        orch, _, vision, mgr = _orch()
        orch.on_game_state(state([]))
        orch.enter_awaiting_removal((3, 15))
        vision.detected[3][3] = 1
        orch._tick_awaiting_removal()
        orch._tick_awaiting_removal()
        vision.detected[3][3] = 0  # removed
        orch._tick_awaiting_removal()
        vision.detected[3][3] = 1  # replaced before N stable ticks reached
        orch._tick_awaiting_removal()
        vision.detected[3][3] = 0  # removed again
        orch._tick_awaiting_removal()
        assert vision.reset_sync_calls == []  # never accumulated enough consecutive stability
        assert PhysicalPlayOrchestrator.PAUSE_REASON_AWAITING_REMOVAL in orch._pause_reasons

    def test_stable_for_n_ticks_resyncs_clears_reason_and_broadcasts_resolved(self):
        orch, _, vision, mgr = _orch(awaiting_removal_stable_ticks=3)
        orch.on_game_state(state([]))
        orch.enter_awaiting_removal((3, 15))
        vision.detected[3][3] = 0  # already empty + board matches digital (all-empty)
        orch._tick_awaiting_removal()
        orch._tick_awaiting_removal()
        assert PhysicalPlayOrchestrator.PAUSE_REASON_AWAITING_REMOVAL in orch._pause_reasons
        orch._tick_awaiting_removal()  # 3rd consecutive stable tick -> resolve
        assert vision.reset_sync_calls  # resync() called
        assert PhysicalPlayOrchestrator.PAUSE_REASON_AWAITING_REMOVAL not in orch._pause_reasons
        assert orch._suspended is False
        assert vision.paused is False  # detection resumed
        assert mgr.broadcasts and mgr.broadcasts[-1][1] == {"type": "physical_engine_error_resolved"}

    def test_timeout_reprompts_via_reminder_broadcast(self):
        now = [0.0]
        orch, _, vision, mgr = _orch(
            clock=lambda: now[0], awaiting_removal_stable_ticks=3, awaiting_removal_remind_interval_s=15.0
        )
        orch.on_game_state(state([]))
        orch.enter_awaiting_removal((3, 15))
        vision.detected[3][3] = 1  # never removed -> never resolves, keeps re-prompting
        orch._tick_awaiting_removal()  # t=0: seeds last_remind_ts, no broadcast yet
        assert mgr.broadcasts == []
        now[0] = 16.0
        orch._tick_awaiting_removal()
        assert len(mgr.broadcasts) == 1
        assert mgr.broadcasts[0][1]["type"] == "physical_awaiting_removal_reminder"
        now[0] = 32.0
        orch._tick_awaiting_removal()
        assert len(mgr.broadcasts) == 2  # re-prompts again after another interval

    def test_unbind_mid_wait_cleans_up(self):
        orch, _, vision, _ = _orch()
        orch.on_game_state(state([]))
        orch.enter_awaiting_removal((3, 15))
        assert vision.paused is True
        orch.on_unbind()
        assert orch._awaiting_removal_context is None
        assert PhysicalPlayOrchestrator.PAUSE_REASON_AWAITING_REMOVAL not in orch._pause_reasons
        assert vision.paused is False

    def test_run_loop_dispatches_to_narrow_check_while_awaiting_removal(self):
        """Integration: the tick loop (_run) must call _tick_awaiting_removal — not
        the full _tick_once — while this reason is active, even though it's also a
        member of _pause_reasons (which would otherwise fully suspend the tick)."""
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=0.01, awaiting_removal_stable_ticks=2),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )
        orch._session_id = "s1"
        orch.on_game_state(state([]))
        orch.enter_awaiting_removal((3, 15))
        vision.detected[3][3] = 0

        async def run():
            orch._task = asyncio.get_running_loop().create_task(orch._run())
            await asyncio.sleep(0.08)
            orch._task.cancel()
            try:
                await orch._task
            except asyncio.CancelledError:
                pass

        asyncio.run(run())
        assert vision.reset_sync_calls  # narrow check ran and resolved via the real loop
        assert PhysicalPlayOrchestrator.PAUSE_REASON_AWAITING_REMOVAL not in orch._pause_reasons


class TestRecoveryReleasedOnGameEnd:
    @staticmethod
    def _lit(**cfg):
        orch, led, vision, _ = _orch(**cfg)
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()
        assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "black"}])
        return orch, led, vision

    def test_run_loop_releases_engine_error_and_clears_lamps_when_the_game_ends(self):
        orch, led, vision = self._lit(tick_interval_s=0.01)
        orch.enter_engine_error((3, 15), "tok-1")
        orch.on_game_state(state([["B", [3, 15], None, 1]], end_result="W+R"))

        async def run():
            task = asyncio.create_task(orch._run())
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 1.0
            while orch._pause_reasons and loop.time() < deadline:
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        asyncio.run(run())

        # 终局后**只剩** game_over:engine_error/awaiting_removal/lag 都已释放,
        # 而 game_over 是有意留下的 —— 它就是「终局后停止比对」那道闸
        # (PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER)。
        assert orch._pause_reasons == {PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER}
        assert vision.game_over is True  # 本局需求已停，独立任务不被generic pause阻塞
        assert vision.paused is False
        assert led.calls[-1] == ("clear",)

    def test_awaiting_removal_is_released_when_the_game_ends(self):
        orch, led, vision = self._lit()
        orch.enter_engine_error((3, 15), "tok-1")
        orch.enter_awaiting_removal((3, 15))
        orch.on_game_state(state([["B", [3, 15], None, 1]], end_result="W+R"))

        assert orch._release_recovery_on_game_end() is True
        assert orch._awaiting_removal_context is None
        # 原来这里剩的是 lag(终局后实体盘还「欠着」)。终局即停止比对之后,lag 在
        # on_game_state 里一并释放 —— 一局结束就不欠任何落子了,而且清 lag 的 `_tick_once`
        # 已被 game_over 的 _suspended 挡住,不在那里清就会永远留着。
        assert orch._pause_reasons == {PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER}
        assert led.calls[-1] == ("clear",)

    def test_nothing_is_released_while_the_game_is_still_running(self):
        orch, led, _ = self._lit()
        orch.enter_engine_error((3, 15), "tok-1")

        assert orch._release_recovery_on_game_end() is False
        assert PhysicalPlayOrchestrator.PAUSE_REASON_ENGINE_ERROR in orch._pause_reasons
        assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "black"}])


def led_calls_for(orch):
    """Last non-empty set_points batch actually applied (helper for the tests above)."""
    return orch._last_points or []


class TestGameOverStopsComparing:
    """终局即停止比对(Fan 2026-09-20 裁定)。

    RK3562 实测那一局终局后视觉仍绑着 26 分 07 秒:732 次落子被拒、全 session 244 次
    「盘面与对局不一致」里有 191 次出在这一段,而那一段的平均检测置信度(0.784)比对局中
    (0.738)**还高** —— 变量是绑定状态,不是光照。
    """

    def test_a_finished_game_pauses_comparison(self):
        orch, _, vision, _ = _orch()
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        assert PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER not in orch._pause_reasons

        orch.on_game_state(state([["B", [3, 15], None, 1]], end_result="W+R"))
        assert PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER in orch._pause_reasons
        assert vision.game_over is True
        assert vision.paused is False

    @pytest.mark.parametrize("game_type", ["free", "ai_ladder_ranked", "pvp_local", "pvp_lobby", "pvp_online"])
    def test_terminal_result_keeps_earlier_history_cursor_idle(self, game_type):
        orch, _, vision, _ = _orch()
        s = {**state([], end_result=None), "game_type": game_type, "terminal_result": "W+R"}
        orch.on_game_state(s)
        assert vision.game_over is True
        assert vision.paused is False
        assert vision.game_over is True
        orch.on_game_state({**s, "current_node_id": 2})
        assert vision.game_over is True

    def test_terminal_frame_demand_restores_when_new_game_has_no_result(self):
        orch, _, vision, _ = _orch()
        orch.on_game_state({**state([], end_result="W+R"), "terminal_result": "W+R"})
        assert vision.game_over is True
        orch.on_game_state({**state([]), "game_id": "next-game"})
        assert vision.game_over is False
        assert vision.paused is False

    def test_counting_is_not_a_finished_game(self):
        """两次虚手之后 `end_result` 已经写上,而 `awaiting_count` 还是真、盘面仍然活着。

        只看 `end_result` 就停,会让一颗阳光鬼子在数子没完时把视觉杀掉。
        """
        orch, _, vision, _ = _orch()
        s = state([["B", [3, 15], None, 1]], end_result="W+R")
        s["awaiting_count"] = True
        orch.on_game_state(s)
        assert PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER not in orch._pause_reasons
        assert vision.paused is False

    def test_undo_after_a_result_brings_the_board_back(self):
        """终局后仍允许悔棋(GamePage 只在升降级局里过滤 undo)。用 pause 而不是 unbind
        的理由就在这里:unbind 是单向门,悔棋回到可下局面后实体盘会一直是死的。"""
        orch, _, vision, _ = _orch()
        orch.on_game_state(state([["B", [3, 15], None, 1]], end_result="W+R"))
        assert vision.game_over is True
        assert vision.paused is False

        orch.on_game_state(state([["B", [3, 15], None, 1]], end_result=None))
        assert PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER not in orch._pause_reasons
        assert vision.paused is False


def test_old_callback_cannot_publish_into_rebound_session_and_delayed_state_is_reread():
    import threading
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.service import VisionService

    async def run():
        vision = VisionService(VisionServiceConfig())
        vision._worker = MagicMock()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(), led=None, vision=vision, session_manager=FakeManager()
        )
        a, b = FakeSessionForBind(state([])), FakeSessionForBind(state([], current_node_id=2002))
        for s in (a, b):
            s.katrain.ai_ladder_commit_lock = threading.RLock()
            s.katrain.game = object()
        vision.bind_session("a", session=a)
        orch.on_bind("a", a)
        old = a.katrain.update_state_callback
        vision.bind_session("b", session=b)
        orch.on_bind("b", b)
        b_source = orch.binding_source
        revision = vision.expected_revision
        old({**state([]), "end_result": "W+R"})
        assert vision.expected_revision == revision
        assert orch.binding_source == b_source
        assert not orch._pause_reasons
        b.katrain._state = state([["B", [4, 15], None, 1]], current_node_id=2003)
        b.katrain.update_state_callback(state([], current_node_id=2002))
        assert orch._latest_state["current_node_id"] == 2003
        assert vision.expected_revision == revision + 1
        repeated = vision.expected_revision
        b.katrain.update_state_callback(state([], current_node_id=2002))
        assert vision.expected_revision == repeated
        await orch.shutdown()

    asyncio.run(run())


def test_ai_thread_queued_callback_retains_original_source_across_rebind():
    import threading
    from unittest.mock import MagicMock
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.service import VisionService

    async def run():
        vision = VisionService(VisionServiceConfig())
        vision._worker = MagicMock()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(), led=None, vision=vision, session_manager=FakeManager()
        )
        a, b = FakeSessionForBind(state([])), FakeSessionForBind(state([], current_node_id=2002))
        vision.bind_session("a", session=a)
        orch.on_bind("a", a)
        callback = a.katrain.update_state_callback
        thread = threading.Thread(target=lambda: callback({**state([]), "end_result": "W+R"}))
        thread.start()
        thread.join()
        # The queued call_soon_threadsafe has not run yet; binding B happens first.
        vision.bind_session("b", session=b)
        orch.on_bind("b", b)
        revision = vision.expected_revision
        applied = asyncio.Event()
        asyncio.get_running_loop().call_soon(applied.set)
        await applied.wait()
        assert vision.expected_revision == revision
        assert orch._latest_state["current_node_id"] == 2002
        assert not orch._pause_reasons
        await orch.shutdown()

    asyncio.run(run())


def test_terminal_history_releases_recovery_but_counting_keeps_it():
    for awaiting_count, expected in [(False, True), (True, False)]:
        orch, led, _, _ = _orch()
        orch.on_game_state(state([]))
        orch.enter_engine_error((3, 15), "token")
        orch.enter_awaiting_removal((3, 15))
        orch.on_game_state(
            {
                **state([], end_result=None if expected else "W+R"),
                "terminal_result": "W+R",
                "awaiting_count": awaiting_count,
            }
        )
        assert orch._release_recovery_on_game_end() is expected
        assert (orch._awaiting_removal_context is None) is expected
        if expected:
            assert led.calls[-1] == ("clear",)


@pytest.mark.parametrize("trigger", ["motion", "dismiss_during_show", "failed_blackout"])
def test_ranked_hint_waits_for_dark_show_before_releasing_vision(trigger):
    import threading
    from types import SimpleNamespace

    class RankedVision(FakeVision):
        token = None
        sensed = False
        finished = None
        deferred = None

        def begin_hint_lighting(self, token, points):
            self.token = token
            self.lit = points
            return True

        def hint_lighting_status(self, token):
            return self.token == token, self.sensed

        def hint_lighting_shown(self, token, *, shown_at):
            assert self.token == token

        def defer_hint_blackout(self, token, *, attempted_at, connection_generation):
            assert self.token == token
            self.deferred = (attempted_at, connection_generation)

        def finish_hint_lighting(self, token, *, shown_at, dark):
            assert self.token == token
            self.finished = (shown_at, dark)
            self.lit = []

    class RankedLed(FakeLed):
        def __init__(self):
            super().__init__()
            self.owner = None
            self.clearing = threading.Event()
            self.ack = threading.Event()
            self.shown_at = None
            self.showing = threading.Event()
            self.send_show = threading.Event()
            self.revoked = threading.Event()
            self.clear_attempts = 0

        def claim_hint(self, owner):
            self.owner = SimpleNamespace(owner=owner, connection_generation=1)
            return self.owner

        def hint_is_current(self, hint):
            return self.owner is hint

        def freeze_hint(self, hint):
            if hint is self.owner:
                self.revoked.set()

        def set_points(self, points, *, strict=False, hint=None, preserve_hint=False):
            assert hint is self.owner and strict
            if trigger == "dismiss_during_show":
                self.showing.set()
                assert self.send_show.wait(1)
                if self.revoked.is_set():
                    return {"ok": False, "shown_at": None}
            self.calls.append(("set_points", points))
            return {"ok": True, "shown_at": time.monotonic()}

        def clear(self, *, strict=False, hint=None, preserve_hint=False):
            assert hint is self.owner and strict
            self.clear_attempts += 1
            self.clearing.set()
            assert self.ack.wait(1)
            if trigger == "failed_blackout":
                return {"ok": False, "shown_at": None}
            self.shown_at = time.monotonic()
            return {"ok": True, "shown_at": self.shown_at}

        def reference_lighting_snapshot(self):
            return SimpleNamespace(
                available=True,
                connection_generation=1,
                shown_revision=1,
                request_revision=1,
                all_dark=True,
                shown_at=self.shown_at,
            )

        def hint_recovery_blackout_at(self, **kwargs):
            return self.shown_at

        def release_hint(self, hint, *, blackout_verified=True):
            assert self.owner is hint
            self.owner = None

    async def run():
        orch, _, _, _ = _orch(clock=time.monotonic)
        orch._led = led = RankedLed()
        orch._vision = vision = RankedVision()
        orch.HINT_TAKEOVER_ACK_S = 0.03
        show = asyncio.create_task(
            orch.show_ranked_hint([(9, 3), (11, 12)], owner="new", position_is_current=lambda: True)
        )
        if trigger == "dismiss_during_show":
            assert await asyncio.to_thread(led.showing.wait, 0.5)
            dismiss = asyncio.create_task(orch.dismiss_ranked_hint(owner="new"))
            revoked_before_show = await asyncio.to_thread(led.revoked.wait, 0.2)
            led.ack.set()
            led.send_show.set()
            assert revoked_before_show
            assert not await show
            assert await dismiss
            assert not led.calls
            return

        assert await show
        assert not vision.paused
        assert led.calls == [
            (
                "set_points",
                [
                    {"row": 9, "col": 3, "color": "red"},
                    {"row": 11, "col": 12, "color": "hint_orange"},
                ],
            )
        ]
        orch._tick_once()
        assert len(led.calls) == 1
        assert not await orch.dismiss_ranked_hint(owner="stale")
        vision.sensed = True
        assert await asyncio.to_thread(led.clearing.wait, 0.5)
        assert vision.finished is None and vision.lit == [(9, 3), (11, 12)]
        led.ack.set()
        await orch._ranked_hint_task
        if trigger == "failed_blackout":
            assert vision.finished is None and vision.deferred is not None
            assert vision.lit == [(9, 3), (11, 12)]
            assert led.clear_attempts == 2
        else:
            assert vision.finished == (led.shown_at, True) and vision.lit == []
        assert led.owner is None

    asyncio.run(run())


def test_game_state_commit_revokes_ranked_hint_without_entering_its_position_validator():
    import threading
    from types import SimpleNamespace

    orch, led, _, _ = _orch()
    runtime_commit = threading.Lock()
    validators_called = []
    revoked = []

    def position_is_current():
        validators_called.append(runtime_commit.locked())
        return True

    hint = SimpleNamespace(
        revoked=False,
        report=False,
        binding="s1",
        source=None,
        lighting=object(),
        position_is_current=position_is_current,
        state_identity=("g1", 1001),
    )
    orch._ranked_hint = hint
    orch._latest_state = {**state([]), "game_id": "g1"}
    led.freeze_hint = revoked.append
    with runtime_commit:
        orch.on_game_state({**state([]), "game_id": "g1"})
        assert not hint.revoked
        orch.on_game_state({**state([], current_node_id=1002), "game_id": "g1"})

    assert validators_called == []
    assert hint.revoked and revoked == [hint.lighting]


class TestEventDrivenWakeupAndObservedNone:
    def test_wake_event_is_lazy_and_on_game_state_wakes_immediately_on_loop_and_cross_thread(self):
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=10.0),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )
        assert orch._wake_event is None

        async def run():
            st0 = state([])
            sess = FakeSessionForBind(st0)
            orch.on_bind("s1", sess)
            await asyncio.sleep(0.02)  # let initial tick settle
            led.calls.clear()

            # On-loop state advance emits AI lamp in < 0.15s despite tick_interval_s=10.0.
            st1 = state([["B", [3, 15], None, 1]], current_node_id=1002)
            sess.katrain._state = st1
            t0 = time.monotonic()
            orch.on_game_state(st1, source=orch.binding_source)
            while not any(c[0] == "set_points" for c in led.calls):
                assert time.monotonic() - t0 < 0.15
                await asyncio.sleep(0.005)
            assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "black"}])

            # Cross-thread call via asyncio.to_thread proves call_soon_threadsafe wakes loop.
            led.calls.clear()
            st2 = state([["B", [3, 15], None, 1], ["W", [4, 15], None, 2]], current_node_id=1003)
            sess.katrain._state = st2
            t1 = time.monotonic()
            await asyncio.to_thread(orch.on_game_state, st2, source=orch.binding_source)
            while not any(c[0] == "set_points" for c in led.calls):
                assert time.monotonic() - t1 < 0.15
                await asyncio.sleep(0.005)
            assert led.calls[-1] == (
                "set_points",
                [{"row": 3, "col": 3, "color": "black"}, {"row": 3, "col": 4, "color": "white"}],
            )
            await orch.shutdown()

        asyncio.run(run())
        # Calling _wake after the loop is closed must be a safe no-op.
        orch._wake()

    def test_same_turn_wake_and_shutdown_cancels_promptly(self):
        async def run():
            for idx in range(20):
                orch = PhysicalPlayOrchestrator(
                    config=PhysicalPlayConfig(tick_interval_s=10.0),
                    led=FakeLed(),
                    vision=FakeVision(),
                    session_manager=FakeManager(),
                    touch_led_activity=lambda: None,
                    clock=time.monotonic,
                )
                st0 = state([])
                sess = FakeSessionForBind(st0)
                orch.on_bind(f"s-{idx}", sess)
                await asyncio.sleep(0.005)
                st1 = state([["B", [3, 15], None, 1]], current_node_id=1002 + idx)
                sess.katrain._state = st1
                orch.on_game_state(st1, source=orch.binding_source)
                # Shut down in the same loop turn without yielding first (Python 3.11 wait_for race).
                t0 = time.monotonic()
                async with asyncio.timeout(0.1):
                    await orch.shutdown()
                assert time.monotonic() - t0 < 0.08

        asyncio.run(run())

    def test_reusing_orchestrator_across_separate_asyncio_runs_resets_wake_event(self):
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=10.0),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )

        async def run_once(session_id: str, col: int):
            sess = FakeSessionForBind(state([]))
            orch.on_bind(session_id, sess)
            await asyncio.sleep(0.02)
            led.calls.clear()
            st = state([["B", [col, 15], None, 1]], current_node_id=2000 + col)
            sess.katrain._state = st
            t0 = time.monotonic()
            orch.on_game_state(st, source=orch.binding_source)
            while not any(c[0] == "set_points" for c in led.calls):
                assert time.monotonic() - t0 < 0.15
                await asyncio.sleep(0.005)
            assert led.calls[-1] == ("set_points", [{"row": 3, "col": col, "color": "black"}])
            await orch.shutdown()

        asyncio.run(run_once("s1", 3))
        asyncio.run(run_once("s2", 5))

    def test_resync_and_pause_clear_methods_wake_run_loop_immediately(self):
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=10.0, hint_timeout_s=10.0),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )

        async def run():
            sess = FakeSessionForBind(state([["B", [3, 15], None, 1]]))
            orch.on_bind("s1", sess)
            await asyncio.sleep(0.02)

            # clear_engine_error wakes immediately to process state changes queued while paused.
            orch.enter_engine_error((3, 15), "tok")
            st2 = state([["B", [3, 15], None, 1], ["W", [4, 15], None, 2]], current_node_id=1002)
            sess.katrain._state = st2
            orch.on_game_state(st2, source=orch.binding_source)
            await asyncio.sleep(0.02)
            led.calls.clear()
            t0 = time.monotonic()
            orch.clear_engine_error()
            while (
                "set_points",
                [{"row": 3, "col": 3, "color": "black"}, {"row": 3, "col": 4, "color": "white"}],
            ) not in led.calls:
                assert time.monotonic() - t0 < 0.15
                await asyncio.sleep(0.005)

            # dismiss_hint wakes immediately to restore pending AI lamps.
            orch.show_hint([(15, 15)])
            await asyncio.sleep(0.01)
            led.calls.clear()
            t1 = time.monotonic()
            orch.dismiss_hint()
            while (
                "set_points",
                [{"row": 3, "col": 3, "color": "black"}, {"row": 3, "col": 4, "color": "white"}],
            ) not in led.calls:
                assert time.monotonic() - t1 < 0.15
                await asyncio.sleep(0.005)

            # clear_awaiting_removal wakes immediately to resume normal tick.
            vision.detected[13][5] = BLACK
            orch.enter_awaiting_removal((5, 5))
            await asyncio.sleep(0.02)
            assert ("set_points", [{"row": 13, "col": 5, "color": "remove"}]) in led.calls
            vision.detected[13][5] = 0
            led.calls.clear()
            t2 = time.monotonic()
            orch.clear_awaiting_removal()
            while (
                "set_points",
                [{"row": 3, "col": 3, "color": "black"}, {"row": 3, "col": 4, "color": "white"}],
            ) not in led.calls:
                assert time.monotonic() - t2 < 0.15
                await asyncio.sleep(0.005)

            # resync wakes immediately without waiting 10.0s.
            led.calls.clear()
            t3 = time.monotonic()
            orch.resync()
            while (
                "set_points",
                [{"row": 3, "col": 3, "color": "black"}, {"row": 3, "col": 4, "color": "white"}],
            ) not in led.calls:
                assert time.monotonic() - t3 < 0.15
                await asyncio.sleep(0.005)

            await orch.shutdown()

        asyncio.run(run())

    @pytest.mark.parametrize(
        "mode_state",
        [
            {
                "game_type": "free",
                "players_info": {
                    "B": {"player_type": "player:human"},
                    "W": {"player_type": "player:ai"},
                },
            },
            {
                "game_type": "pvp_online",
                "platform_my_color": "B",
                "players_info": {
                    "B": {"player_type": "player:human"},
                    "W": {"player_type": "player:human"},
                },
            },
            {
                "game_type": "pvp_lobby",
                "platform_my_color": "B",
                "players_info": {
                    "B": {"player_type": "player:human"},
                    "W": {"player_type": "player:human"},
                },
            },
        ],
        ids=["ai_vs_human", "pvp_online", "pvp_lobby"],
    )
    def test_observed_none_emits_placement_led_without_mutating_planner_or_advancing_reminders(self, mode_state):
        now = [10.0]
        orch, led, vision, mgr = _orch(clock=lambda: now[0], reminder_after_s=30.0)
        vision.detected = None
        orch.on_game_state({**state([["W", [3, 15], None, 1]]), **mode_state})
        orch._tick_once()

        assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "white"}])
        assert orch.board_caught_up is False
        assert vision.paused is True
        assert (3, 3) not in orch._planner._observed_once

        now[0] = 60.0
        orch._tick_once()
        assert orch._behind_since is None
        assert mgr.broadcasts == []

        # Once a real observation arrives without the stone, it still lights; when placed, it clears.
        vision.detected = np.zeros((19, 19), dtype=int).tolist()
        orch._tick_once()
        assert (3, 3) not in orch._planner._observed_once
        assert orch.board_caught_up is False
        vision.detected[3][3] = WHITE
        orch._tick_once()
        assert (3, 3) in orch._planner._observed_once
        assert led.calls[-1] == ("clear",)
        assert orch.board_caught_up is True

    def test_observed_none_preserves_pending_removal_and_empty_plan_leaves_lamps_untouched(self):
        orch, led, vision, _ = _orch(extra_stone_debounce_ticks=2)
        # 1) Pending removal preserved across observed=None until real frame confirms removal.
        orch.on_game_state(state([["W", [5, 5], None, 1], ["B", [3, 15], None, 2]]))
        vision.detected[13][5] = WHITE
        vision.detected[3][3] = BLACK
        orch._tick_once()
        orch.on_game_state(state([["B", [3, 15], None, 2]], current_node_id=1002))
        vision.detected = None
        orch._tick_once()
        assert (13, 5) in orch._planner._removal_pending
        assert led.calls[-1] == ("set_points", [{"row": 13, "col": 5, "color": "remove"}])

        # Clear removal with real frame.
        vision.detected = np.zeros((19, 19), dtype=int).tolist()
        vision.detected[3][3] = BLACK
        orch._tick_once()
        assert led.calls[-1] == ("clear",)

        # 2) Debounced extra lamp remains untouched when observed becomes None and plan.points is empty.
        vision.detected[9][9] = BLACK
        orch._tick_once()
        orch._tick_once()
        assert led.calls[-1] == ("set_points", [{"row": 9, "col": 9, "color": "remove"}])
        before = len(led.calls)
        vision.detected = None
        orch._tick_once()
        assert len(led.calls) == before
        assert orch._last_points == [{"row": 9, "col": 9, "color": "remove"}]

    @pytest.mark.parametrize("awaiting_count", [False, True])
    def test_end_result_clears_lamps_even_when_observed_is_none(self, awaiting_count):
        orch, led, vision, _ = _orch()
        orch.on_game_state(state([["B", [3, 15], None, 1]]))
        orch._tick_once()
        assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "black"}])

        vision.detected = None
        orch.on_game_state(
            {
                **state([["B", [3, 15], None, 1]], end_result="W+R", current_node_id=1002),
                "awaiting_count": awaiting_count,
            }
        )
        orch._tick_once()
        assert led.calls[-1] == ("clear",)
        assert orch.board_caught_up is True

    def test_run_loop_clears_active_leds_on_normal_game_end_with_observed_none(self):
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        vision.detected = None
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=10.0),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )

        async def run():
            st1 = {
                **state([["B", [3, 15], None, 1]], current_node_id=1001),
                "players_info": {
                    "B": {"player_type": "player:ai"},
                    "W": {"player_type": "player:human"},
                },
            }
            sess = FakeSessionForBind(st1)
            orch.on_bind("s1", sess)
            t0 = time.monotonic()
            while ("set_points", [{"row": 3, "col": 3, "color": "black"}]) not in led.calls:
                assert time.monotonic() - t0 < 0.25
                await asyncio.sleep(0.005)
            assert orch.board_caught_up is False

            led.calls.clear()
            st2 = {
                **st1,
                "end_result": "W+R",
                "awaiting_count": False,
                "current_node_id": 1002,
            }
            sess.katrain._state = st2
            t1 = time.monotonic()
            orch.on_game_state(st2, source=orch.binding_source)
            while ("clear",) not in led.calls:
                assert time.monotonic() - t1 < 0.25
                await asyncio.sleep(0.005)
            assert led.calls[-1] == ("clear",)
            assert orch.board_caught_up is True
            assert orch._pause_reasons == {PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER}
            assert vision.lit == []
            await orch.shutdown()

        asyncio.run(run())

    def test_run_iteration_preserves_other_pause_and_lamp_owners_on_game_over(self):
        from types import SimpleNamespace

        # 1) Legacy HINT owns LEDs until dismissed; once dismissed, _run_iteration clears and marks caught_up.
        orch, led, _, _ = _orch(hint_timeout_s=10.0)
        orch.on_game_state(state([["B", [3, 15], None, 1]], current_node_id=1001))
        orch._tick_once()
        assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "black"}])

        async def run_hint_case():
            orch.show_hint([(10, 10)])
            await asyncio.sleep(0.01)
            led.calls.clear()
            orch.on_game_state(
                {**state([["B", [3, 15], None, 1]], end_result="W+R", current_node_id=1002), "awaiting_count": False}
            )
            orch._run_iteration()
            assert PhysicalPlayOrchestrator.PAUSE_REASON_HINT in orch._pause_reasons
            assert PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER in orch._pause_reasons
            assert ("clear",) not in led.calls

            orch.dismiss_hint()
            orch._run_iteration()
            assert orch._pause_reasons == {PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER}
            assert led.calls[-1] == ("clear",)
            assert orch.board_caught_up is True
            await orch.shutdown()

        asyncio.run(run_hint_case())

        # 2) Post-game-over attention task keeps ownership in _run_iteration.
        orch2, led2, _, _ = _orch()
        orch2.on_game_state({**state([], end_result="W+R", current_node_id=1002), "awaiting_count": False})
        orch2._run_iteration()
        led2.calls.clear()

        async def run_attention_case():
            orch2.show_attention([(4, 5)], source="judge")
            assert orch2._attention_task is not None
            orch2._run_iteration()
            assert ("clear",) not in led2.calls
            assert orch2._attention_task is not None
            await orch2.shutdown()

        asyncio.run(run_attention_case())

        # 3) REMOTE_DISCONNECTED is preserved if active during game over.
        orch3, led3, _, _ = _orch()
        orch3.enter_remote_disconnected()
        led3.calls.clear()
        orch3.on_game_state({**state([], end_result="W+R", current_node_id=1002), "awaiting_count": False})
        orch3._run_iteration()
        assert orch3.remote_disconnected is True
        assert orch3.board_caught_up is False
        assert led3.calls == []

        # 4) Active _ranked_hint keeps ownership until closed.
        orch4, led4, _, _ = _orch()
        orch4._ranked_hint = SimpleNamespace(
            revoked=False,
            report=False,
            binding="s1",
            source=None,
            lighting=object(),
            position_is_current=lambda: True,
            state_identity=(None, 1001),
        )
        led4.freeze_hint = lambda _h: None
        orch4.on_game_state({**state([], end_result="W+R", current_node_id=1002), "awaiting_count": False})
        orch4._run_iteration()
        assert led4.calls == []

    def test_on_game_state_captures_loop_reference_against_concurrent_clear(self):
        import threading

        orch, _, _, _ = _orch()
        scheduled = []

        class RaceLoop:
            def is_closed(self):
                # Simulate shutdown() clearing orch._loop right after `is not None`.
                orch._loop = None
                return False

            def call_soon_threadsafe(self, fn):
                scheduled.append(fn)

        orch._loop = RaceLoop()
        errors = []

        def worker():
            try:
                orch.on_game_state(state([]))
            except Exception as exc:  # pragma: no cover - captured for assertion
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join()
        assert errors == []
        assert len(scheduled) == 1

    def test_on_game_state_cross_thread_concurrent_with_shutdown_never_raises(self):
        import threading

        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=10.0),
            led=FakeLed(),
            vision=FakeVision(),
            session_manager=FakeManager(),
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )

        async def run():
            errors = []
            for idx in range(30):
                sess = FakeSessionForBind(state([]))
                orch.on_bind(f"s-{idx}", sess)
                source = orch.binding_source
                start_gate = threading.Event()
                stop = threading.Event()

                def hammer():
                    if not start_gate.wait(timeout=1.0):
                        return
                    for _ in range(50):
                        if stop.is_set():
                            break
                        try:
                            orch.on_game_state(state([], current_node_id=idx + 1), source=source)
                        except Exception as exc:  # pragma: no cover
                            errors.append(exc)
                        time.sleep(0.0001)

                t = threading.Thread(target=hammer)
                t.start()
                await asyncio.sleep(0.001)
                start_gate.set()
                await orch.shutdown()
                stop.set()
                t.join(timeout=2.0)
                assert not t.is_alive()
            assert errors == []

        asyncio.run(run())

    def test_pvp_local_keeps_leds_off_even_on_digital_advance_and_observed_none(self):
        orch, led, vision, _ = _orch()
        vision.detected = None
        orch.on_game_state(
            {
                **state([["B", [3, 15], None, 1]]),
                "game_type": "pvp_local",
                "players_info": {
                    "B": {"player_type": "player:human"},
                    "W": {"player_type": "player:human"},
                },
            }
        )
        orch._tick_once()
        assert not any(c[0] == "set_points" for c in led.calls)
        assert orch.board_caught_up is True


class TestAttentionPreemption:
    def test_authoritative_board_advance_preempts_attention_and_emits_ai_lamp_immediately(self):
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=10.0, attention_timeout_s=3.0, hint_blink_period_s=0.02),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )

        async def run():
            st1 = {
                **state([["B", [3, 15], None, 1]], current_node_id=1001),
                "players_info": {
                    "B": {"player_type": "player:human"},
                    "W": {"player_type": "player:ai"},
                },
            }
            sess = FakeSessionForBind(st1)
            orch.on_bind("s1", sess)
            vision.detected[3][3] = BLACK
            await asyncio.sleep(0.02)

            orch.show_attention([(4, 5)], source="vision")
            await asyncio.sleep(0.02)
            assert orch._attention_task is not None

            led.calls.clear()
            st2 = {
                **state([["B", [3, 15], None, 1], ["W", [4, 15], None, 2]], current_node_id=1002),
                "players_info": {
                    "B": {"player_type": "player:human"},
                    "W": {"player_type": "player:ai"},
                },
            }
            sess.katrain._state = st2
            t0 = time.monotonic()
            orch.on_game_state(st2, source=orch.binding_source)
            assert orch._attention_task is None
            while ("set_points", [{"row": 3, "col": 4, "color": "white"}]) not in led.calls:
                assert time.monotonic() - t0 < 0.15
                await asyncio.sleep(0.005)
            await orch.shutdown()

        asyncio.run(run())

    def test_game_end_preempts_attention_after_pause_game_over_without_restoring_old_lamps(self):
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=10.0, attention_timeout_s=3.0, hint_blink_period_s=0.02),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )

        async def run():
            st1 = {
                **state([["W", [3, 15], None, 1]], current_node_id=1001),
                "players_info": {
                    "B": {"player_type": "player:human"},
                    "W": {"player_type": "player:ai"},
                },
            }
            sess = FakeSessionForBind(st1)
            orch.on_bind("s1", sess)
            await asyncio.sleep(0.02)
            assert led.calls[-1] == ("set_points", [{"row": 3, "col": 3, "color": "white"}])

            orch.show_attention([(4, 5)], source="vision")
            await asyncio.sleep(0.02)
            assert orch._attention_task is not None

            before = len(led.calls)
            st2 = {**st1, "end_result": "W+R", "current_node_id": 1002}
            sess.katrain._state = st2
            orch.on_game_state(st2, source=orch.binding_source)
            assert orch._attention_task is None
            assert PhysicalPlayOrchestrator.PAUSE_REASON_GAME_OVER in orch._pause_reasons
            assert not any(call[0] == "set_points" for call in led.calls[before:])
            assert led.calls[-1] == ("clear",)
            await orch.shutdown()

        asyncio.run(run())

    def test_stone_change_across_missing_identity_to_identified_state_preempts_attention(self):
        led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
        orch = PhysicalPlayOrchestrator(
            config=PhysicalPlayConfig(tick_interval_s=10.0, attention_timeout_s=3.0, hint_blink_period_s=0.02),
            led=led,
            vision=vision,
            session_manager=mgr,
            touch_led_activity=lambda: None,
            clock=time.monotonic,
        )

        async def run():
            st1 = {
                "stones": [],
                "board_size": [19, 19],
                "end_result": None,
                "players_info": {
                    "B": {"player_type": "player:ai"},
                    "W": {"player_type": "player:human"},
                },
            }
            sess = FakeSessionForBind(st1)
            orch.on_bind("s1", sess)
            await asyncio.sleep(0.02)

            # 1) Direct (None, None) -> ("g1", 1002) with stone change preempts attention and emits lamp.
            orch.show_attention([(4, 5)], source="vision")
            await asyncio.sleep(0.02)
            assert orch._attention_task is not None

            led.calls.clear()
            st2 = {
                **st1,
                "stones": [["B", [3, 15], None, 1]],
                "game_id": "g1",
                "current_node_id": 1002,
            }
            sess.katrain._state = st2
            t0 = time.monotonic()
            orch.on_game_state(st2, source=orch.binding_source)
            assert orch._attention_task is None
            while ("set_points", [{"row": 3, "col": 3, "color": "black"}]) not in led.calls:
                assert time.monotonic() - t0 < 0.15
                await asyncio.sleep(0.005)

            # 2) Metadata-only transitions across missing identity do not spuriously preempt.
            sess.katrain._state = st1
            orch.on_game_state(st1, source=orch.binding_source)
            orch.clear_attention("vision")
            orch.show_attention([(4, 5)], source="vision")
            await asyncio.sleep(0.02)
            assert orch._attention_task is not None

            st_same = {**st1, "game_id": "g1", "current_node_id": 1001}
            sess.katrain._state = st_same
            orch.on_game_state(st_same, source=orch.binding_source)
            assert orch._attention_task is not None

            sess.katrain._state = st1
            orch.on_game_state(st1, source=orch.binding_source)
            assert orch._attention_task is not None
            await orch.shutdown()

        asyncio.run(run())


def test_run_direct_cancel_never_swallows_cancellation_across_timeout_and_wake_boundaries():
    """Cancelling orch._task directly (with _stopping=False) across timeout
    expirations and same-turn event.set() + cancel() boundaries must exit promptly
    without swallowing CancelledError or hanging."""

    async def run():
        for idx in range(24):
            mode = idx % 3
            yields = idx % 8
            tick_interval = 0.0 if mode == 0 else (10.0 if mode == 1 else 0.002)
            orch, _, _, _ = _orch(tick_interval_s=tick_interval)
            assert orch._stopping is False
            orch._task = asyncio.get_running_loop().create_task(orch._run())
            try:
                if mode == 2:
                    await asyncio.sleep(0.002)
                for _ in range(yields):
                    await asyncio.sleep(0)
                if mode in (1, 2):
                    orch._wake()
                orch._task.cancel()
                try:
                    await asyncio.wait_for(asyncio.shield(orch._task), timeout=0.5)
                except asyncio.TimeoutError:
                    pytest.fail(
                        f"orch._task swallowed CancelledError and hung (idx={idx}, mode={mode}, yields={yields})"
                    )
                except asyncio.CancelledError:
                    pass
                assert orch._task.done()
            finally:
                orch._stopping = True
                orch._wake()
                if orch._task is not None and not orch._task.done():
                    orch._task.cancel()
                    await asyncio.wait({orch._task}, timeout=0.2)

    asyncio.run(run())


def test_preempting_attention_on_board_advance_does_not_emit_redundant_clear():
    led, vision, mgr = FakeLed(), FakeVision(), FakeManager()
    orch = PhysicalPlayOrchestrator(
        config=PhysicalPlayConfig(tick_interval_s=10.0, attention_timeout_s=3.0, hint_blink_period_s=0.02),
        led=led,
        vision=vision,
        session_manager=mgr,
        touch_led_activity=lambda: None,
        clock=time.monotonic,
    )

    async def run():
        st1 = {
            **state([["B", [3, 15], None, 1]], current_node_id=1001),
            "players_info": {
                "B": {"player_type": "player:human"},
                "W": {"player_type": "player:ai"},
            },
        }
        sess = FakeSessionForBind(st1)
        orch.on_bind("s1", sess)
        vision.detected[3][3] = BLACK
        await asyncio.sleep(0.02)

        orch.show_attention([(4, 5)], source="vision")
        await asyncio.sleep(0.02)
        led.calls.clear()

        st2 = {
            **state([["B", [3, 15], None, 1], ["W", [4, 15], None, 2]], current_node_id=1002),
            "players_info": {
                "B": {"player_type": "player:human"},
                "W": {"player_type": "player:ai"},
            },
        }
        sess.katrain._state = st2
        orch.on_game_state(st2, source=orch.binding_source)
        await asyncio.sleep(0.02)
        assert ("set_points", [{"row": 3, "col": 4, "color": "white"}]) in led.calls
        assert ("clear",) not in led.calls
        await orch.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize(
    "mode_fields,expected_points",
    [
        # AI Play
        (
            {
                "game_type": "ai",
                "players_info": {"B": {"player_type": "player:human"}, "W": {"player_type": "player:ai"}},
            },
            [{"row": 3, "col": 15, "color": "white"}],
        ),
        # Golaxy remote engine plays W while both seats are marked human
        (
            {
                "game_type": "golaxy",
                "platform_engine_color": "W",
                "players_info": {"B": {"player_type": "player:human"}, "W": {"player_type": "player:human"}},
            },
            [{"row": 3, "col": 15, "color": "white"}],
        ),
        # PvP Online / Lobby guides opponent (W when platform_my_color is B)
        ({"game_type": "pvp_online", "platform_my_color": "B"}, [{"row": 3, "col": 15, "color": "white"}]),
        ({"game_type": "pvp_lobby", "platform_my_color": "B"}, [{"row": 3, "col": 15, "color": "white"}]),
        # Free play (both human, no AI/remote) emits no placement LEDs
        (
            {
                "game_type": "free",
                "players_info": {"B": {"player_type": "player:human"}, "W": {"player_type": "player:human"}},
            },
            None,
        ),
        # PvP Local keeps LEDs off during play
        (
            {
                "game_type": "pvp_local",
                "players_info": {"B": {"player_type": "player:human"}, "W": {"player_type": "player:human"}},
            },
            None,
        ),
    ],
)
def test_gameplay_modes_emit_expected_guidance_across_all_modes(mode_fields, expected_points):
    orch, led, _, _ = _orch()
    st = {**state([["W", [15, 15], None, 1]], current_node_id=2001), **mode_fields}
    orch.on_game_state(st)
    orch._tick_once()
    set_calls = [c for c in led.calls if c[0] == "set_points"]
    if expected_points is None:
        assert set_calls == []
    else:
        assert set_calls[-1] == ("set_points", expected_points)
