"""Server side of the ambient LED brightness loop (2026-09-22): one led_glow reading per lamp steers the guidance
brightness toward LED_GLOW_TARGET by the square root of the ratio (the glow grows ~brightness^2)."""

import json
import logging
from types import SimpleNamespace

import pytest

from katrain.web.core.led_service import MIN_GUIDANCE_SCALE
from katrain.web.server import (
    LED_GLARE_MAX_GLOW,
    LED_GLOW_DEADBAND,
    LED_GLOW_TARGET,
    _adjust_led_brightness,
    _load_guidance_scale,
)


class _Led:
    def __init__(self, scale=1.0):
        self.guidance_scale = scale
        self.set_calls = []

    def set_guidance_scale(self, scale):
        self.set_calls.append(scale)
        self.guidance_scale = scale


def _app(scale=1.0, settled=False, hardware_vision_dir=None):
    """一个跨多次读数保留状态的 app —— 锁定位和落盘都挂在 app.state 上,`_run` 那种
    每次新建的写法看不见它们(旧用例正因如此对本文件新增的三条规则完全免疫)。"""
    return SimpleNamespace(
        state=SimpleNamespace(led=_Led(scale), led_glow_settled=settled, hardware_vision_dir=hardware_vision_dir)
    )


GLARE = 0.30  # 参考帧里 30% 的 ROI 已经死白 = 一片盖住灯的镜面反光
NO_GLARE = 0.0  # 手挡住 / 灯没亮 / 几何锁指错地方:参考帧在那儿是正常曝光


def _read(app, score, ok=True, area=450, reason="", clipped=NO_GLARE, row=15, col=15):
    reading = {
        "row": row,
        "col": col,
        "ok": ok,
        "score": score,
        "area": area,
        "reason": reason,
        "clipped": clipped,
    }
    _adjust_led_brightness(app, reading, logging.getLogger("t"))
    return app.state.led


def _run(scale, score, ok=True, area=450):
    return _read(_app(scale), score, ok=ok, area=area)


def test_a_glow_four_times_the_target_halves_the_brightness():
    led = _run(1.0, 4 * LED_GLOW_TARGET)
    assert led.set_calls == [pytest.approx(0.5)]


def test_a_glow_near_the_target_changes_nothing():
    assert _run(0.5, LED_GLOW_TARGET * 1.1).set_calls == []


def test_a_dim_glow_brightens_but_a_lamp_already_at_full_brightness_stops_there():
    assert _run(0.3, LED_GLOW_TARGET / 4).guidance_scale == pytest.approx(0.6)
    assert _run(1.0, LED_GLOW_TARGET / 4).set_calls == []  # daylight: cannot go brighter


def test_one_reading_moves_the_brightness_at_most_by_the_step_limits():
    assert _run(1.0, 100 * LED_GLOW_TARGET).guidance_scale == pytest.approx(0.5)
    assert _run(0.1, LED_GLOW_TARGET / 100).guidance_scale == pytest.approx(0.2)
    assert _run(MIN_GUIDANCE_SCALE, 100 * LED_GLOW_TARGET).set_calls == []  # already at the floor


def test_a_glow_that_grows_with_the_square_of_the_brightness_settles_instead_of_swinging():
    # 2026-09-22 night, (17,4): stepping by the ratio itself went 0.21 -> 0.16 -> 0.39 -> 0.16 -> 0.08
    scale, seen = 1.0, []
    for _ in range(6):  # one lamp per move
        led = _run(scale, 4 * LED_GLOW_TARGET * scale**2)  # the glow at full brightness: 4x the target
        scale = led.guidance_scale
        seen.append(scale)
    assert seen[-1] == seen[-2] and 0.8 <= 4 * seen[-1] ** 2 <= 1.25
    assert all(b <= a for a, b in zip(seen, seen[1:]))  # never overshoots back up


def test_an_unusable_reading_changes_nothing():
    for ok, score in ((False, 5 * LED_GLOW_TARGET), (True, 0.0)):
        assert _run(1.0, score, ok=ok).set_calls == []


def test_a_glow_larger_than_any_lamp_is_not_the_lamp():
    # 2026-09-22 night, (7,18): score 645k over 21108 px, peak 55 -- the whole scene changed
    assert _run(0.5, 10 * LED_GLOW_TARGET, area=21108).set_calls == []
    assert _run(0.5, 10 * LED_GLOW_TARGET, area=1975).set_calls == [pytest.approx(0.25)]  # a full-brightness lamp


# ── 目标值本身的闸(2026-09-24 上板实测后补) ───────────────────────────────────────
#
# 上面每一条用例都写成「相对 LED_GLOW_TARGET」—— 于是**目标定错时它们全部照绿**。
# 09-24 就是这么过去的:目标 60000 让环把亮度精确地调到「读数 = 60000」,而 60000 恰恰是
# 白子认不出来的读数。Fan 的第一手白子从 10:43:32 到 10:59:01 整整 16 分钟没进检测板,
# `caught_up` 一直为假,编排器挂着 lag 暂停,整局卡住 —— 而这一族用例一条都没红。
#
# 所以这两条断言**不许引用 LED_GLOW_TARGET**,只认实测锚点的字面量。
RECOGNISABLE_GLOW = 35_000.0  # 09-22 17:35 实测:这个读数下,压在亮灯上的白子仍能认出
UNRECOGNISABLE_GLOW = 60_000.0  # 09-24 实测:环调到这个读数,白子 16 分钟没认出来(认出时 W0.45 擦线)
FIELD_BARE_LAMP = 79_056.0  # 09-24 10:43:32 裸灯实测读数(满亮度)


def test_the_target_is_not_above_a_glow_white_stones_are_known_to_survive():
    """白子透光:灯比这个读数亮,它就不是一颗白子而是一团光。

    环只能在**裸灯**上测(子压上去之后 led_glow 读的就不是灯了),所以每颗子只有一次
    调整机会 —— 目标定高了不会在下一帧自我纠正,而是整局卡死。宁可偏暗。
    """
    assert LED_GLOW_TARGET <= RECOGNISABLE_GLOW
    assert LED_GLOW_TARGET < UNRECOGNISABLE_GLOW


def test_the_brightest_reading_seen_on_the_board_lands_in_one_step_at_a_survivable_glow():
    """79056 是 09-24 那局裸灯的实测读数,一次读数就要压到白子活得下来的亮度。

    断言落在**预测读数**上而不是 scale 上:scale 是手段,读数才是白子认不认得出的那个量。
    glow ~ brightness²,所以新读数 = 旧读数 × scale²。

    ⚠️ 已知未验证的前提:这里的「预测」用的是实现自己假设的平方律,现场**还没有**调整后的
    复测读数做第二个锚点。真实指数若小于 2,实际读数比这里预测的更暗(闸偏保守);若大于 2,
    这条闸会偏乐观。下次上板时补一条「调整后裸灯读数」的实测值,把 predicted 换成字面量。
    """
    led = _run(1.0, FIELD_BARE_LAMP)
    assert led.set_calls, "这个读数必须触发一次调整,不能落进死区"
    predicted = FIELD_BARE_LAMP * led.guidance_scale**2
    assert predicted <= RECOGNISABLE_GLOW
    # 也不能暗到人看不见灯
    assert led.guidance_scale > MIN_GUIDANCE_SCALE * 2


# ── Fan 2026-09-24 定的四条规则 ────────────────────────────────────────────────
#
# 现场:重启把引导亮度重置回满亮度 1.0(`_guidance_scale` 从不落盘),开局第一手 AI 落子的灯
# 以满亮度点亮,裸灯读数 79056;白子透光,压上去就是一团光,16 分钟没进检测板、整局卡死。
#
#   1 收敛到目标后锁定,正常读数不再动它   2 亮度落盘,重启从它起步
#   3 灯落在镜面反光上、相机读不出来 ⇒ 调亮全局   4 调亮同时解锁,让干净读数收回来
#
# 规则 3 为什么改全局而不是只对那一个点(Fan 的裁定):已经调好的那个全局值本身也只是在未知条件下
# 取的一次样 —— 没人记录第一次收敛时那盏灯底下有没有反光,所以它没有当基准的资格。
# 规则 4 是规则 3 的必然推论:不解锁则一次反光永久锁死高亮度,之后所有位置的白子都认不出来。


def test_once_converged_a_normal_reading_no_longer_moves_the_brightness():
    """规则 1「如非必要就不再变化」—— 这里是「非必要」那一半:偏差在 2 倍以内就别动它。"""
    app = _app(0.6, settled=True)
    _read(app, LED_GLOW_TARGET / 0.6)  # ratio 0.6:出了死区,本来会调暗
    assert app.state.led.set_calls == []
    _read(app, LED_GLOW_TARGET / 1.8)  # ratio 1.8:出了死区,本来会调亮
    assert app.state.led.set_calls == []
    assert app.state.led_glow_settled is True


def test_a_reading_off_by_more_than_twice_reopens_the_loop():
    """规则 1 的另一半:偏到 2 倍以上就是「必要」。

    没有这条,锁定之后**唯一的出路是调亮**(反光那条),于是:天黑了环回不来;更要命的是
    上次落盘的要是个坏值,它活过每一次重启,而仓里没有任何接口/按钮/命令行能清掉那个文件 ——
    盒子就永久性地对这个环失聪了。这条让坏值自己走出来。
    """
    app = _app(1.0, settled=True)  # 落盘回来的坏值:满亮度 + 已锁定
    _read(app, FIELD_BARE_LAMP)  # 09-24 那次的裸灯读数,ratio 0.44
    assert app.state.led.guidance_scale < 1.0, "偏了一倍多还锁着,就是 09-24 那个状态"
    assert app.state.led_glow_settled is False  # 重新开环,让它收敛到对的值


def test_a_reading_inside_the_deadband_is_what_latches_it():
    app = _app(0.6)
    assert app.state.led_glow_settled is False
    _read(app, LED_GLOW_TARGET)  # 正中目标 = 死区内
    assert app.state.led_glow_settled is True
    assert app.state.led.set_calls == []  # 落进死区本来就不该动


def test_a_lamp_lost_in_specular_glare_brightens_and_unlatches():
    # 期望值写**字面量**(0.6 × 1.25)而不是 import LED_GLARE_BRIGHTEN_STEP 再乘一遍 ——
    # 那样写期望值和被测值同源,把常量改错也照绿,正是 LED_GLOW_TARGET 那个洞的翻版。
    app = _app(0.6, settled=True)
    _read(app, 0.0, ok=False, reason="low_signal", clipped=GLARE)
    assert app.state.led.guidance_scale == pytest.approx(0.75)
    assert app.state.led_glow_settled is False


def test_glare_can_brighten_at_most_once_per_convergence():
    """棘轮闸。调亮的同时解锁,而调亮又只在已锁定时发生 ⇒ 一次收敛之后最多抬一步。

    去掉 `and settled`:0.665 →1.25→ 0.831 →1.25→ 1.00,两次误判就回到 09-24 那个卡死
    16 分钟的亮度**并落盘**;而 led_glow 只在有新灯点亮时才产生,白子认不出就没有下一个读数,
    环再也下不来 —— 唯一出口是 5 分钟熄灯 failsafe,正是这次要消灭的那个绕法。
    """
    app = _app(0.665, settled=True)
    for _ in range(6):  # 连着六盏灯全被反光吃掉
        _read(app, 0.0, ok=False, reason="low_signal", clipped=GLARE)
    assert app.state.led.guidance_scale == pytest.approx(0.665 * 1.25)
    assert app.state.led.set_calls == [pytest.approx(0.665 * 1.25)]  # 只抬了一次


def test_glare_while_still_converging_does_nothing():
    """还没调好就撞上反光:手上没有「已知安全的值」可以往上抬一步,只能等下一盏干净的灯。"""
    app = _app(0.6, settled=False)
    _read(app, 0.0, ok=False, reason="low_signal", clipped=GLARE)
    assert app.state.led.set_calls == []
    assert app.state.led_glow_settled is False


def test_a_glare_brighten_cannot_overshoot_past_what_white_stones_survive():
    """反光调亮是在「灯根本看不见」时盲调的一步,一步都不许把读数推过白子认不出的那条线。

    ⚠️ 这条闸的第一版**量错了对象**:它拿 `RECOGNISABLE_GLOW × STEP²` 算最坏情形,可是
    收敛态并不停在目标值 —— 死区是 ratio∈[0.8,1.25],读数可以停在 LED_GLOW_TARGET/0.8 = 43750。
    从那里抬满 1.25 步是 68359,**越过 60000**。仿真里复现了这一格(稳态最坏读数 67478)。
    所以最坏情形要**扫过整个死区**,不是取目标值那一点。
    """
    for ratio in (LED_GLOW_DEADBAND[0], 1.0, LED_GLOW_DEADBAND[1]):
        settled_score = LED_GLOW_TARGET / ratio  # 收敛可能停在死区里的任何读数
        app = _app(0.6, settled=True)
        app.state.led_glow_settled_score = settled_score
        _read(app, 0.0, ok=False, reason="low_signal", clipped=GLARE)
        step = app.state.led.guidance_scale / 0.6
        worst = settled_score * step**2  # glow ~ brightness²
        assert worst < UNRECOGNISABLE_GLOW, f"收敛在 {settled_score:.0f} 时抬一步会到 {worst:.0f}"
        assert worst <= LED_GLARE_MAX_GLOW * 1.001, f"抬一步到 {worst:.0f},超过了自己定的天花板"


def test_a_glare_brighten_without_a_remembered_score_still_cannot_run_away():
    """落盘文件缺 settled_score(旧版本写的文件 / 坏值归零)时的退路:只受 STEP 约束。

    这条不是「安全」的证明,是把退化路径的边界钉住 —— 它比有 settled_score 时更宽,
    所以必须确认它至少不会一步冲上满亮度。
    """
    app = _app(0.6, settled=True)
    app.state.led_glow_settled_score = 0.0
    _read(app, 0.0, ok=False, reason="low_signal", clipped=GLARE)
    assert app.state.led.guidance_scale == pytest.approx(0.75)  # 0.6 x 1.25,字面量


def test_a_failure_that_is_not_glare_changes_nothing_and_keeps_the_latch():
    """判据必须落在 clipped 上,不能落在 reason 上。

    这四种原因**在 reason 上是同一个字符串**:白灯纯绿 (0,255,0)、黑灯纯红,BGR 通道 0(蓝)
    按构造没有灯信号 ⇒ 必然 low_signal 且 score=0.0;三通道全失败时 max 返回第一个 ⇒ reason
    恒为蓝通道的 low_signal。原来那版用 reason 当判据,等于把下面每一种都当成反光去调亮。
    """
    for cause in ("手挡在灯上", "串口掉线灯根本没亮", "几何锁过期 ROI 指到别处", "两团光分不清"):
        app = _app(0.6, settled=True)
        _read(app, 0.0, ok=False, reason="low_signal", clipped=NO_GLARE)
        assert app.state.led.set_calls == [], cause
        assert app.state.led_glow_settled is True, cause


def test_after_a_glare_brighten_the_next_clean_reading_pulls_it_back_down():
    """规则 4 的要害:反光调亮之后必须能收回来,否则一次反光就把整盘白子毁掉。"""
    app = _app(0.6, settled=True)
    _read(app, 0.0, ok=False, reason="low_signal", clipped=GLARE)
    brightened = app.state.led.guidance_scale
    assert brightened > 0.6
    # 下一盏灯不在反光上,读数明显偏亮 ⇒ 环该把亮度压回去。
    # 这里**不**拿实现自己的平方律去推算「下一次读数应该是多少」:那样构造出来的输入和被测的
    # 算法同源,平方律错了测试也照样自洽。只用「比目标亮得多」这一条与平方律无关的性质。
    _read(app, LED_GLOW_TARGET * 3)
    assert app.state.led.guidance_scale < brightened


def test_the_learned_brightness_survives_a_restart(tmp_path):
    """规则 2 —— 这一条直接对着 09-24 那次故障:重启回满亮度,用户就要先卡一手。"""
    app = _app(1.0, hardware_vision_dir=str(tmp_path))
    _read(app, 4 * LED_GLOW_TARGET)  # 学到一个更暗的值
    learned = app.state.led.guidance_scale
    assert learned < 1.0
    assert (tmp_path / "led" / "guidance.json").exists()

    fresh = _app(1.0, hardware_vision_dir=str(tmp_path))  # 重启:LedService 又是 1.0
    _load_guidance_scale(fresh, logging.getLogger("t"))
    assert fresh.state.led.guidance_scale == pytest.approx(learned)


def test_settling_without_a_scale_change_still_writes_the_latch(tmp_path):
    """落盘条件里那半个 `or now_settled != settled` 专为这一格存在。

    读数正中死区时 scale 一点不动,但「已经调好了」这件事必须活过重启 —— 否则每次开机都要
    重新收敛一遍,而「重新收敛」的代价是让用户先卡一手(09-24 那次故障的成本正是这个)。
    写回 `if changed:` 这一条就会红;顺带把落盘的 JSON 字段和取值一起钉死。
    """
    app = _app(0.6, hardware_vision_dir=str(tmp_path))
    _read(app, LED_GLOW_TARGET)  # ratio = 1.0,正中死区
    assert app.state.led.set_calls == []  # 亮度确实没动
    saved = json.loads((tmp_path / "led" / "guidance.json").read_text(encoding="utf-8"))
    assert saved == {
        "guidance_scale": pytest.approx(0.6),
        "settled": True,
        # 收敛时那次读数也要活过重启:没有它,下次撞上反光的盲抬那一步会退回按目标值算,
        # 而死区允许收敛在 43750,按目标值算会抬过 60000 那条线。
        "settled_score": pytest.approx(LED_GLOW_TARGET),
    }

    fresh = _app(1.0, hardware_vision_dir=str(tmp_path))  # 重启
    _load_guidance_scale(fresh, logging.getLogger("t"))
    assert fresh.state.led_glow_settled is True  # 不必再收敛一遍
    assert fresh.state.led.guidance_scale == pytest.approx(0.6)


def test_a_corrupt_state_file_does_not_block_startup(tmp_path):
    (tmp_path / "led").mkdir()
    (tmp_path / "led" / "guidance.json").write_text("{not json", encoding="utf-8")
    app = _app(1.0, hardware_vision_dir=str(tmp_path))
    _load_guidance_scale(app, logging.getLogger("t"))
    assert app.state.led.guidance_scale == 1.0  # 回落到默认,不抛


def test_a_state_file_holding_nan_does_not_silently_pin_the_lamp_at_its_dimmest(tmp_path):
    """`json.loads` 默认收 NaN,而 set_guidance_scale 的 min/max 夹取对 NaN 返回**下界** ——
    一个坏文件会把引导灯静默钉在 0.08(人几乎看不见灯),日志里一句异常都没有。"""
    (tmp_path / "led").mkdir()
    (tmp_path / "led" / "guidance.json").write_text('{"guidance_scale": NaN, "settled": true}', encoding="utf-8")
    app = _app(1.0, hardware_vision_dir=str(tmp_path))
    _load_guidance_scale(app, logging.getLogger("t"))
    assert app.state.led.guidance_scale == 1.0  # 回落到默认,不是回落到最暗
    assert app.state.led_glow_settled is False


def test_without_a_hardware_vision_dir_nothing_is_persisted_and_nothing_breaks():
    app = _app(1.0)  # 没配 --hardware-vision-dir
    _read(app, 4 * LED_GLOW_TARGET)
    assert app.state.led.guidance_scale < 1.0  # 内存里照常生效
    _load_guidance_scale(app, logging.getLogger("t"))  # 不抛


def test_mtime_expired_nighttime_guidance_resets_to_daylight_safe_start_while_preserving_json_schema(tmp_path):
    import os
    import time
    from katrain.web.server import DAYLIGHT_SAFE_START_SCALE, GUIDANCE_STATE_MAX_AGE_S

    led_dir = tmp_path / "led"
    led_dir.mkdir()
    path = led_dir / "guidance.json"
    path.write_text(json.dumps({"guidance_scale": 0.20, "settled": True, "settled_score": 35000.0}), encoding="utf-8")
    stale_ts = time.time() - (GUIDANCE_STATE_MAX_AGE_S + 120.0)
    os.utime(path, (stale_ts, stale_ts))

    fresh = _app(1.0, hardware_vision_dir=str(tmp_path))
    _load_guidance_scale(fresh, logging.getLogger("t"))
    assert fresh.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)
    assert fresh.state.led_glow_settled is False


def test_consecutive_distinct_dim_failures_lift_scale_without_exposure_metadata():
    import time
    import katrain.web.server as server
    from katrain.web.server import DAYLIGHT_SAFE_START_SCALE, LED_GLOW_MAX_AREA

    assert server.DAYLIGHT_AMBIENT_THRESHOLD == 350.0

    # 1) Same (row, col) repeated 4x must never boost 0.25 -> 0.75, and 1st unusable must not touch last_active_at
    same_coord_app = _app(0.25, settled=True)
    recent_active = time.time()
    same_coord_app.state.led_glow_last_active_at = recent_active
    for _ in range(4):
        same_coord_app.state.led.set_calls = []
        _adjust_led_brightness(
            same_coord_app,
            {"row": 15, "col": 3, "ok": False, "reason": "low_signal", "score": 0.0, "clipped": 0.0, "area": 0},
            logging.getLogger("t"),
        )
        assert same_coord_app.state.led.guidance_scale == pytest.approx(0.25)
        assert same_coord_app.state.led.set_calls == []
        assert same_coord_app.state.led_consecutive_unusable == 1
        assert same_coord_app.state.led_glow_last_active_at == recent_active

    # 2) ambiguous_blobs (score > 0), glare, oversized area, missing coord, disconnects, and before >= 0.75 never boost
    for reason, kwargs in (
        ("ambiguous_blobs", {"row": 1, "col": 1, "score": 12000.0, "clipped": 0.0, "area": 400}),
        ("glare", {"row": 1, "col": 1, "score": 0.0, "clipped": GLARE, "area": 0}),
        ("oversized_area", {"row": 1, "col": 1, "score": 0.0, "clipped": 0.0, "area": LED_GLOW_MAX_AREA + 1}),
        ("missing_coord", {"row": None, "col": 1, "score": 0.0, "clipped": 0.0, "area": 0}),
    ):
        app = _app(0.25, settled=False)
        _adjust_led_brightness(
            app,
            {"row": 0, "col": 0, "ok": False, "reason": "low_signal", "score": 0.0, "clipped": 0.0, "area": 0},
            logging.getLogger("t"),
        )
        _adjust_led_brightness(
            app,
            {"ok": False, "reason": "ambiguous_blobs" if reason == "ambiguous_blobs" else "low_signal", **kwargs},
            logging.getLogger("t"),
        )
        assert app.state.led.guidance_scale == pytest.approx(0.25), reason
        assert app.state.led_consecutive_unusable == 0, reason
        assert app.state.led_last_unusable_coord is None, reason

    # Disconnected transport or Board A disconnected
    for conn_attrs in (
        {"is_connected": lambda: False, "is_board_connected": lambda: True},
        {"is_connected": lambda: True, "is_board_connected": lambda: False},
    ):
        app = _app(0.25, settled=False)
        for name, fn in conn_attrs.items():
            setattr(app.state.led, name, fn)
        for coord in ((2, 2), (2, 3)):
            _adjust_led_brightness(
                app,
                {
                    "row": coord[0],
                    "col": coord[1],
                    "ok": False,
                    "reason": "low_signal",
                    "score": 0.0,
                    "clipped": 0.0,
                    "area": 0,
                },
                logging.getLogger("t"),
            )
        assert app.state.led.guidance_scale == pytest.approx(0.25)

    # before >= 0.75 never boosts
    high_app = _app(DAYLIGHT_SAFE_START_SCALE, settled=False)
    for coord in ((4, 4), (4, 5)):
        _adjust_led_brightness(
            high_app,
            {
                "row": coord[0],
                "col": coord[1],
                "ok": False,
                "reason": "no_blob",
                "score": 0.0,
                "clipped": 0.0,
                "area": 0,
            },
            logging.getLogger("t"),
        )
    assert high_app.state.led.set_calls == []
    assert high_app.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)

    # 3) Two consecutive distinct low_signal / no_blob failures while connected and before < 0.75 boost to 0.75
    boost_app = _app(0.25, settled=True)
    boost_app.state.led.is_connected = lambda: True
    boost_app.state.led.is_board_connected = lambda: True
    boost_app.state.led_glow_settled_score = 35000.0
    boost_app.state.led_glow_last_active_at = None

    _adjust_led_brightness(
        boost_app,
        {"row": 15, "col": 3, "ok": False, "reason": "low_signal", "score": 0.0, "clipped": 0.0, "area": 0},
        logging.getLogger("t"),
    )
    assert boost_app.state.led.guidance_scale == pytest.approx(0.25)
    assert boost_app.state.led.set_calls == []
    assert boost_app.state.led_glow_last_active_at is None

    _adjust_led_brightness(
        boost_app,
        {"row": 16, "col": 4, "ok": False, "reason": "no_blob", "score": 0.0, "clipped": 0.0, "area": 0},
        logging.getLogger("t"),
    )
    assert boost_app.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)
    assert boost_app.state.led.set_calls == [pytest.approx(DAYLIGHT_SAFE_START_SCALE)]
    assert boost_app.state.led_glow_settled is False
    assert boost_app.state.led_glow_settled_score == 0.0
    assert boost_app.state.led_consecutive_unusable == 0
    assert boost_app.state.led_last_unusable_coord is None
    assert boost_app.state.led_glow_last_active_at is not None

    # 4) glare and settled resets led_last_unusable_coord = None so a prior failed coord can count again later
    glare_app = _app(0.25, settled=True)
    glare_app.state.led_glow_settled_score = 35000.0
    _adjust_led_brightness(
        glare_app,
        {"row": 5, "col": 5, "ok": False, "reason": "low_signal", "score": 0.0, "clipped": 0.0, "area": 0},
        logging.getLogger("t"),
    )
    assert glare_app.state.led_last_unusable_coord == (5, 5)
    _adjust_led_brightness(
        glare_app,
        {"row": 6, "col": 6, "ok": False, "reason": "low_signal", "score": 0.0, "clipped": GLARE, "area": 0},
        logging.getLogger("t"),
    )
    assert glare_app.state.led_glow_settled is False
    assert glare_app.state.led_last_unusable_coord is None
    assert glare_app.state.led_consecutive_unusable == 0
    # Now (5, 5) counts as #1 again, and (5, 6) triggers boost
    _adjust_led_brightness(
        glare_app,
        {"row": 5, "col": 5, "ok": False, "reason": "low_signal", "score": 0.0, "clipped": 0.0, "area": 0},
        logging.getLogger("t"),
    )
    assert glare_app.state.led_consecutive_unusable == 1
    _adjust_led_brightness(
        glare_app,
        {"row": 5, "col": 6, "ok": False, "reason": "low_signal", "score": 0.0, "clipped": 0.0, "area": 0},
        logging.getLogger("t"),
    )
    assert glare_app.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)


def test_runtime_stale_gap_unlocks_usable_reading_and_boosts_first_dim_miss(tmp_path):
    import os
    import time
    from katrain.web.server import DAYLIGHT_SAFE_START_SCALE, GUIDANCE_STATE_MAX_AGE_S

    # 1) Non-expired guidance.json preserves path.stat().st_mtime in led_glow_last_active_at
    led_dir = tmp_path / "led"
    led_dir.mkdir()
    path = led_dir / "guidance.json"
    path.write_text(json.dumps({"guidance_scale": 0.20, "settled": True, "settled_score": 35000.0}), encoding="utf-8")
    recent_ts = time.time() - 60.0
    os.utime(path, (recent_ts, recent_ts))
    expected_mtime = path.stat().st_mtime

    fresh = _app(1.0, hardware_vision_dir=str(tmp_path))
    fresh.state.led_glow_last_active_at = 999999.0
    _load_guidance_scale(fresh, logging.getLogger("t"))
    assert fresh.state.led.guidance_scale == pytest.approx(0.20)
    assert fresh.state.led_glow_settled is True
    assert fresh.state.led_glow_last_active_at == pytest.approx(expected_mtime)

    # 2) Expired guidance.json clears led_glow_last_active_at to None
    stale_ts = time.time() - (GUIDANCE_STATE_MAX_AGE_S + 120.0)
    os.utime(path, (stale_ts, stale_ts))
    expired = _app(1.0, hardware_vision_dir=str(tmp_path))
    expired.state.led_glow_last_active_at = 999999.0
    _load_guidance_scale(expired, logging.getLogger("t"))
    assert expired.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)
    assert expired.state.led_glow_settled is False
    assert expired.state.led_glow_last_active_at is None

    # 3) Runtime gap > 1800s at 0.15: nighttime target reading stays 0.15 & settled=True
    night_app = _app(0.15, settled=True)
    night_app.state.led_glow_settled_score = LED_GLOW_TARGET
    night_app.state.led_glow_last_active_at = time.time() - (GUIDANCE_STATE_MAX_AGE_S + 60.0)
    _read(night_app, LED_GLOW_TARGET)
    assert night_app.state.led.guidance_scale == pytest.approx(0.15)
    assert night_app.state.led.set_calls == []
    assert night_app.state.led_glow_settled is True

    # 4) Runtime gap > 1800s at 0.15: dim usable reading (inside relatch if settled) unlocks & steps up
    dim_app = _app(0.15, settled=True)
    dim_app.state.led_glow_settled_score = LED_GLOW_TARGET
    dim_app.state.led_glow_last_active_at = time.time() - (GUIDANCE_STATE_MAX_AGE_S + 60.0)
    _read(dim_app, 0.55 * LED_GLOW_TARGET)
    assert dim_app.state.led.guidance_scale == pytest.approx(0.15 * ((1.0 / 0.55) ** 0.5))
    assert dim_app.state.led_glow_settled is False

    # 5) Runtime gap > 1800s at 0.20: low_signal boosts immediately on lamp #1 (0.20 -> 0.75)
    miss_app = _app(0.20, settled=True)
    miss_app.state.led_glow_settled_score = LED_GLOW_TARGET
    miss_app.state.led_glow_last_active_at = time.time() - (GUIDANCE_STATE_MAX_AGE_S + 60.0)
    _read(miss_app, 0.0, ok=False, area=0, reason="low_signal", clipped=NO_GLARE)
    assert miss_app.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)
    assert miss_app.state.led.set_calls == [pytest.approx(DAYLIGHT_SAFE_START_SCALE)]
    assert miss_app.state.led_glow_settled is False
    assert miss_app.state.led_glow_settled_score == 0.0


def test_dimmed_brightness_steps_smoothly_upward_without_bouncing_to_floor():
    from katrain.web.server import DAYLIGHT_SAFE_START_SCALE

    app = _app(DAYLIGHT_SAFE_START_SCALE, settled=False)
    _read(app, 4.0 * LED_GLOW_TARGET, area=200)
    assert app.state.led.guidance_scale == pytest.approx(0.375)

    _read(app, 0.5 * LED_GLOW_TARGET, area=200)
    assert app.state.led.guidance_scale == pytest.approx(0.375 * (2.0**0.5))
    assert app.state.led.guidance_scale < DAYLIGHT_SAFE_START_SCALE


def test_deprecated_software_ae_cli_flag_coerces_to_hardware_and_ae_target_is_noop(monkeypatch, caplog):
    import sys
    import katrain.web.server as server

    parser = server.build_parser()
    default_args = parser.parse_args([])
    assert default_args.vision_auto_exposure is None

    parsed = parser.parse_args(["--vision-auto-exposure", "software", "--vision-ae-target", "145"])
    assert parsed.vision_auto_exposure == "software"
    assert parsed.vision_ae_target == "145"

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert server._coerce_vision_auto_exposure("software", logging.getLogger("t")) == "hardware"
    assert "deprecated" in caplog.text.lower()
    assert server._coerce_vision_auto_exposure(None, logging.getLogger("t")) is None
    assert server._coerce_vision_auto_exposure("hardware", logging.getLogger("t")) == "hardware"
    assert server._coerce_vision_auto_exposure("off", logging.getLogger("t")) == "off"

    monkeypatch.setattr(server.settings, "_vision_config", None, raising=False)
    monkeypatch.setattr(server.settings, "_led_config", None, raising=False)
    monkeypatch.setattr(server.settings, "_capture_config", None, raising=False)
    monkeypatch.setattr(server.settings, "_physical_play_config", None, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["katrain", "--vision-model", "m.onnx", "--vision-auto-exposure", "software", "--vision-ae-target", "145"],
    )
    monkeypatch.setattr(server, "build_frontend", lambda **kwargs: None)
    monkeypatch.setattr(server, "create_app", lambda **kwargs: object())
    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        SimpleNamespace(
            config=SimpleNamespace(LOGGING_CONFIG={"formatters": {"default": {}, "access": {}}}),
            run=lambda app, **kwargs: None,
        ),
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="katrain_web"):
        server.run_web()
    assert "deprecated" in caplog.text.lower()
    assert server.settings._vision_config is not None
    assert server.settings._vision_config.auto_exposure == "hardware"

    # Omitted --vision-auto-exposure resolves to VisionServiceConfig's hardware default.
    monkeypatch.setattr(server.settings, "_vision_config", None, raising=False)
    monkeypatch.setattr(sys, "argv", ["katrain", "--vision-model", "m.onnx"])
    server.run_web()
    assert server.settings._vision_config is not None
    assert server.settings._vision_config.auto_exposure == "hardware"


def test_daylight_threshold_requires_exposure_le_50_and_ambient_ge_350():
    from katrain.web.server import DAYLIGHT_AMBIENT_THRESHOLD, DAYLIGHT_SAFE_START_SCALE, _is_daylight_exposure

    assert DAYLIGHT_AMBIENT_THRESHOLD == 350.0
    # Nighttime overexposure at exp=100.0, median=190 -> ambient_proxy=315.4 must NOT classify as daylight
    night_data = {
        "row": 5,
        "col": 5,
        "ok": True,
        "score": 0.6 * LED_GLOW_TARGET,
        "area": 300,
        "reason": "",
        "clipped": NO_GLARE,
        "suppression_active": True,
        "explicit_exposure": 100.0,
        "ambient_proxy": 315.4,
    }
    assert _is_daylight_exposure(night_data) is False

    # Even if ambient_proxy >= 350, exp > 50 must NOT classify as daylight
    assert (
        _is_daylight_exposure({"suppression_active": True, "explicit_exposure": 75.0, "ambient_proxy": 400.0}) is False
    )
    # Suppression inactive -> never daylight
    assert (
        _is_daylight_exposure({"suppression_active": False, "explicit_exposure": 25.0, "ambient_proxy": 600.0}) is False
    )
    # Confirmed daylight: suppression_active=True, exp <= 50.0, ambient_proxy >= 350.0
    assert (
        _is_daylight_exposure({"suppression_active": True, "explicit_exposure": 50.0, "ambient_proxy": 350.0}) is True
    )

    # At night (exp=100, ambient=315.4), settled=True at 0.25 with ratio=1.67 stays settled (no daylight boost)
    night_app = _app(0.25, settled=True)
    _adjust_led_brightness(night_app, night_data, logging.getLogger("t"))
    assert night_app.state.led.guidance_scale == pytest.approx(0.25)
    assert night_app.state.led.set_calls == []

    # In daylight (exp=50, ambient=400), settled=True at 0.25 with ratio=1.67 breaks RELATCH and lifts to 0.75
    day_app = _app(0.25, settled=True)
    day_data = {**night_data, "explicit_exposure": 50.0, "ambient_proxy": 400.0}
    _adjust_led_brightness(day_app, day_data, logging.getLogger("t"))
    assert day_app.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)
    assert day_app.state.led_glow_settled is False


def test_daylight_dimmed_prevents_075_0375_ping_pong():
    from katrain.web.server import DAYLIGHT_SAFE_START_SCALE, _handle_ambient_update

    app = _app(DAYLIGHT_SAFE_START_SCALE, settled=False)
    app.state.led_daylight_dimmed = False
    app.state.led_in_daylight = True

    day_meta = {"suppression_active": True, "explicit_exposure": 50.0, "ambient_proxy": 420.0}
    # 1) Too bright at 0.75 -> dims to 0.375 and latches led_daylight_dimmed=True
    _adjust_led_brightness(
        app,
        {
            "row": 3,
            "col": 3,
            "ok": True,
            "score": 4.0 * LED_GLOW_TARGET,
            "area": 300,
            "reason": "",
            "clipped": 0.0,
            **day_meta,
        },
        logging.getLogger("t"),
    )
    assert app.state.led.guidance_scale == pytest.approx(0.375)
    assert app.state.led_daylight_dimmed is True

    # 2) Next reading at target score=35_000 stays at 0.375 (no bounce to 0.75)
    app.state.led.set_calls = []
    _adjust_led_brightness(
        app,
        {
            "row": 4,
            "col": 4,
            "ok": True,
            "score": LED_GLOW_TARGET,
            "area": 300,
            "reason": "",
            "clipped": 0.0,
            **day_meta,
        },
        logging.getLogger("t"),
    )
    assert app.state.led.guidance_scale == pytest.approx(0.375)
    assert app.state.led.set_calls == []
    assert app.state.led_glow_settled is True

    # 3) Another daylight ambient_update must NOT bounce 0.375 back to 0.75 while led_daylight_dimmed is True
    _handle_ambient_update(
        app, {"suppression_active": True, "explicit_exposure": 25.0, "ambient_proxy": 600.0}, logging.getLogger("t")
    )
    assert app.state.led.guidance_scale == pytest.approx(0.375)
    assert app.state.led.set_calls == []


def test_ambient_update_proactively_lifts_daylight_guidance_floor_and_unlocks_on_daylight_exit(tmp_path):
    from katrain.web.server import DAYLIGHT_SAFE_START_SCALE, _handle_ambient_update

    app = _app(0.25, settled=True, hardware_vision_dir=str(tmp_path))
    app.state.led_daylight_dimmed = False
    app.state.led_in_daylight = False

    # 1) Entering daylight proactively lifts 0.25 -> 0.75 and clears settled
    _handle_ambient_update(
        app,
        {"suppression_active": True, "explicit_exposure": 50.0, "ambient_proxy": 420.0},
        logging.getLogger("t"),
    )
    assert app.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)
    assert app.state.led_glow_settled is False
    assert app.state.led_in_daylight is True

    # Verify persisted guidance.json preserves exact 3-key schema
    saved = json.loads((tmp_path / "led" / "guidance.json").read_text(encoding="utf-8"))
    assert set(saved.keys()) == {"guidance_scale", "settled", "settled_score"}

    # 2) Settle in daylight, then clouds roll in (exp 20 -> 75, daylight True -> False)
    app.state.led_glow_settled = True
    app.state.led_daylight_dimmed = True
    _handle_ambient_update(
        app,
        {"suppression_active": True, "explicit_exposure": 75.0, "ambient_proxy": 260.0},
        logging.getLogger("t"),
    )
    assert app.state.led_in_daylight is False
    assert app.state.led_glow_settled is False
    assert app.state.led_daylight_dimmed is False

    # Now a score=65_000 reading (in [60_000, 70_000] relatch blind band) dims immediately instead of staying stuck
    _read(app, 65_000.0)
    assert app.state.led.guidance_scale < DAYLIGHT_SAFE_START_SCALE

    # 3) suppression_active=False also unlocks settled and led_daylight_dimmed
    app.state.led_glow_settled = True
    app.state.led_daylight_dimmed = True
    _handle_ambient_update(
        app,
        {"suppression_active": False, "explicit_exposure": None, "ambient_proxy": None},
        logging.getLogger("t"),
    )
    assert app.state.led_in_daylight is False
    assert app.state.led_glow_settled is False
    assert app.state.led_daylight_dimmed is False


def test_lazy_handoff_closure_raises_runtime_error_when_vision_missing_or_false():
    from katrain.web.server import _make_runtime_exposure_handoff

    app = SimpleNamespace(state=SimpleNamespace(vision=None))
    handoff = _make_runtime_exposure_handoff(app)

    # 1) app.state.vision is None -> RuntimeError
    with pytest.raises(RuntimeError):
        handoff(50.0)

    # 2) Fake without seed_runtime_exposure -> RuntimeError
    app.state.vision = SimpleNamespace()
    with pytest.raises(RuntimeError):
        handoff(50.0)

    # 3) seed_runtime_exposure returns False -> RuntimeError
    app.state.vision = SimpleNamespace(seed_runtime_exposure=lambda _exp: False)
    with pytest.raises(RuntimeError):
        handoff(50.0)

    # 4) seed_runtime_exposure returns True -> succeeds
    seen: list[float] = []
    app.state.vision = SimpleNamespace(seed_runtime_exposure=lambda exp: seen.append(exp) or True)
    handoff(50.0)
    assert seen == [50.0]


@pytest.mark.asyncio
async def test_vision_event_pump_consumes_ambient_update_without_ws_forwarding():
    import asyncio
    from katrain.web.server import DAYLIGHT_SAFE_START_SCALE, _vision_event_pump

    ws_q: asyncio.Queue = asyncio.Queue()
    move_q: asyncio.Queue = asyncio.Queue()
    events = [
        {
            "type": "ambient_update",
            "data": {"suppression_active": True, "explicit_exposure": 50.0, "ambient_proxy": 420.0},
        }
    ]
    polled = asyncio.Event()

    class _FakeVision:
        bound_session_id = None

        def poll_events(self):
            batch = list(events)
            events.clear()
            if batch:
                polled.set()
            return batch

    app = SimpleNamespace(
        state=SimpleNamespace(
            vision=_FakeVision(),
            led=_Led(0.25),
            led_glow_settled=True,
            led_daylight_dimmed=False,
            led_in_daylight=False,
            hardware_vision_dir=None,
            hardware_recovery_gate=None,
            vision_ws_clients={"c1": ws_q},
            vision_move_queue=move_q,
            vision_pump_wake=asyncio.Event(),
            vision_pump_loop=asyncio.get_running_loop(),
        )
    )
    app.state.vision_pump_wake.set()
    task = asyncio.create_task(_vision_event_pump(app))
    try:
        await asyncio.wait_for(polled.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    assert app.state.led.guidance_scale == pytest.approx(DAYLIGHT_SAFE_START_SCALE)
    assert app.state.led_in_daylight is True
    assert ws_q.empty()
    assert move_q.empty()


def test_led_glow_syncs_daylight_state_for_ambient_and_glow_daylight_exit():
    from katrain.web.server import DAYLIGHT_SAFE_START_SCALE, _handle_ambient_update

    # (a) Entering suppression at explicit_exposure=50.0 with ambient_proxy < 350 sets led_in_daylight = False
    app = _app(DAYLIGHT_SAFE_START_SCALE, settled=False)
    app.state.led_daylight_dimmed = False
    app.state.led_in_daylight = True
    _handle_ambient_update(
        app,
        {"suppression_active": True, "explicit_exposure": 50.0, "ambient_proxy": 320.0},
        logging.getLogger("t"),
    )
    assert app.state.led_in_daylight is False

    # (b) Subsequent led_glow at explicit_exposure=50.0 with ambient_proxy >= 350 sets led_in_daylight = True
    _adjust_led_brightness(
        app,
        {
            "row": 3,
            "col": 3,
            "ok": True,
            "score": 4.0 * LED_GLOW_TARGET,
            "area": 300,
            "reason": "",
            "clipped": NO_GLARE,
            "suppression_active": True,
            "explicit_exposure": 50.0,
            "ambient_proxy": 420.0,
        },
        logging.getLogger("t"),
    )
    assert app.state.led_in_daylight is True
    assert app.state.led_daylight_dimmed is True
    assert app.state.led.guidance_scale == pytest.approx(0.375)

    # Converge at 0.375 while still in daylight
    _adjust_led_brightness(
        app,
        {
            "row": 4,
            "col": 4,
            "ok": True,
            "score": LED_GLOW_TARGET,
            "area": 300,
            "reason": "",
            "clipped": NO_GLARE,
            "suppression_active": True,
            "explicit_exposure": 50.0,
            "ambient_proxy": 420.0,
        },
        logging.getLogger("t"),
    )
    assert app.state.led_glow_settled is True
    assert app.state.led_daylight_dimmed is True

    # (c) Later upward ambient_update (50 -> 75, still suppression_active=True, now_daylight=False)
    # unlocks both led_glow_settled=False and led_daylight_dimmed=False
    _handle_ambient_update(
        app,
        {"suppression_active": True, "explicit_exposure": 75.0, "ambient_proxy": 260.0},
        logging.getLogger("t"),
    )
    assert app.state.led_in_daylight is False
    assert app.state.led_glow_settled is False
    assert app.state.led_daylight_dimmed is False

    # (d1) Legacy led_glow payload without "suppression_active" leaves daylight flags untouched
    legacy_app = _app(0.6, settled=True)
    legacy_app.state.led_in_daylight = True
    legacy_app.state.led_daylight_dimmed = True
    _read(legacy_app, 65_000.0)  # ratio ~0.538 inside RELATCH [0.5, 2.0]
    assert legacy_app.state.led_in_daylight is True
    assert legacy_app.state.led_glow_settled is True
    assert legacy_app.state.led_daylight_dimmed is True
    assert legacy_app.state.led.set_calls == []

    # (d2) led_glow payload WITH "suppression_active" crossing out of daylight unlocks both flags
    # before evaluating settled / daylight_dimmed so score=65_000 dims cleanly
    glow_exit_app = _app(0.6, settled=True)
    glow_exit_app.state.led_in_daylight = True
    glow_exit_app.state.led_daylight_dimmed = True
    _adjust_led_brightness(
        glow_exit_app,
        {
            "row": 5,
            "col": 5,
            "ok": True,
            "score": 65_000.0,
            "area": 300,
            "reason": "",
            "clipped": NO_GLARE,
            "suppression_active": True,
            "explicit_exposure": 75.0,
            "ambient_proxy": 260.0,
        },
        logging.getLogger("t"),
    )
    assert glow_exit_app.state.led_in_daylight is False
    assert glow_exit_app.state.led_glow_settled is False
    assert glow_exit_app.state.led_daylight_dimmed is False
    assert glow_exit_app.state.led.guidance_scale < 0.6
    assert len(glow_exit_app.state.led.set_calls) == 1


def test_within_daylight_exposure_step_up_unlocks_settled_while_preserving_daylight_dimmed(caplog):
    from katrain.web.server import _handle_ambient_update

    logger = logging.getLogger("test_within_daylight_step_up")
    app = _app(0.375, settled=True)
    app.state.led_in_daylight = True
    app.state.led_daylight_dimmed = True
    app.state.led_last_explicit_exposure = None

    # 1) Initial daylight ambient_update at explicit_exposure=20.0 (ambient_proxy >= 350)
    _handle_ambient_update(
        app,
        {"suppression_active": True, "explicit_exposure": 20.0, "ambient_proxy": 500.0},
        logger,
    )
    assert app.state.led_in_daylight is True
    assert app.state.led_glow_settled is True
    assert app.state.led_daylight_dimmed is True
    assert app.state.led_last_explicit_exposure == pytest.approx(20.0)
    assert app.state.led.set_calls == []

    # 2) Within-daylight exposure step-up 20.0 -> 30.0 (ambient_proxy >= 350 on both):
    # unlocks led_glow_settled=False while preserving led_daylight_dimmed=True (no bounce to 0.75)
    _handle_ambient_update(
        app,
        {"suppression_active": True, "explicit_exposure": 30.0, "ambient_proxy": 400.0},
        logger,
    )
    assert app.state.led_in_daylight is True
    assert app.state.led_glow_settled is False
    assert app.state.led_daylight_dimmed is True
    assert app.state.led_last_explicit_exposure == pytest.approx(30.0)
    assert app.state.led.guidance_scale == pytest.approx(0.375)
    assert app.state.led.set_calls == []

    # 3) Subsequent 64,500 ADU led_glow (inside [0.5, 2.0] relatch band) dims cleanly instead of logging "settled"
    caplog.clear()
    with caplog.at_level(logging.INFO, logger=logger.name):
        _adjust_led_brightness(
            app,
            {
                "row": 6,
                "col": 6,
                "ok": True,
                "score": 64_500.0,
                "area": 300,
                "reason": "",
                "clipped": NO_GLARE,
                "suppression_active": True,
                "explicit_exposure": 30.0,
                "ambient_proxy": 400.0,
            },
            logger,
        )
    assert app.state.led.guidance_scale < 0.375
    assert len(app.state.led.set_calls) == 1
    assert "(settled," not in caplog.text
    assert "(converging," in caplog.text

    # 4) Leaving suppression clears led_last_explicit_exposure to None
    _handle_ambient_update(
        app,
        {"suppression_active": False, "explicit_exposure": None, "ambient_proxy": None},
        logger,
    )
    assert app.state.led_last_explicit_exposure is None
