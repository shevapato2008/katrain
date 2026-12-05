import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';
import { Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle } from '@mui/material';
import { useNavigate, useLocation } from 'react-router-dom';
import { backToState } from '../hooks/useBackTo';
import { useGeometry } from '../context/GeometryContext';
import GeometryCalibrationScreen from '../components/vision/GeometryCalibrationScreen';
import { useVision } from '../context/VisionContext';
import { KioskPagebar } from '../shell/KioskPagebar';
import { KioskScrollZone } from '../shell/KioskScrollZone';
import { KioskSecLabel } from '../shell/KioskSecLabel';
import KioskSetupBoard from '../components/board/KioskSetupBoard';
import { interpolate } from '../utils/interpolate';
import {
  FREE_KOMI_MAX, FREE_KOMI_VALUES, HANDICAP_LABEL, RULES, RULE_LABEL,
  TIME_PRESETS, TIME_TRACK_ORDER, handicapKeysFor, resolveGameTerms,
  type HandicapKey,
} from '../utils/setupOptions';
import { SetupPopoverHost } from '../components/setup/SetupPopoverHost';
import { SetupSelect } from '../components/setup/SetupSelect';
import { SetupDerived } from '../components/setup/SetupDerived';
import { playInputState, writePlayOnBoard } from '../utils/playInput';
import { readAudioPref, subscribeAudioPref, writeAudioPref } from '../../utils/audioPrefs';
import { API } from '../../api';
import { useTranslation } from '../../hooks/useTranslation';
import { useAuth } from '../../context/AuthContext';
import { writeActiveSession } from '../utils/activeSession';
import { Icon } from '../shell/icons';
import { emphasized } from '../components/setup/emphasized';
import { useCompanion } from '../../companion/CompanionContext';

/**
 * 屏 04 本地对局 · 开局设置(`sample-go/shots/04-setup-local.png`,L2 布局 A)。
 *
 * 首页「本地对局」那张卡唯一的落点。**和屏 02/03 同一副骨架**(左盘 516 + 16 + 右栏 460,
 * 右栏整栏滚,主行动键钉在栏底),差别是这一边**没有引擎对手**:没有棋力、没有 AI 策略、
 * 也没有「我执」—— 两个人面对面坐着,谁执黑是他们自己坐好的,不是这块屏上的一次选择。
 * 多出来的是**两个姓名输入**:四家里只有围棋有,因为面对面下完要记谱,谱上得有名字。
 *
 * ## 稿子这一屏有两处不成立,都按仓里的事实写
 *
 * ① **`.setnote` 第一句**。稿子写「终局两人自己确认死活」—— 仓里没有死子交互,
 *    数子是 KataGo 目差估计(`server.py` 的 `/api/count/request`)。v2 §2 D1 撤掉对局屏的
 *    「领地」「AI 支招」,双 pass 后自动数子(§3.4)⇒ 说明改成「屏上不给提示和形势判断;
 *    双方各停一手后自动数子,死活按引擎判断」,并补上「中途退出不存谱」(D2)。
 *    **这句话要等 v2 S2 合入才成立。**(F7,2026-09-14:文案表定稿后再收一版,见 note3_*)
 *
 * ② **`.setnote` 第二句的后半**。稿子写「段位只有**在线大厅的定级队列**会改」——
 *    定级赛不在在线大厅,在「升降级对弈」:`LobbyPage.tsx:151` 那句挡人的话原文是
 *    「先在『升降级对弈』打完 5 局定级赛,才能进行人人排位」。而权威在
 *    `interface.py:258`:`RANK_MOVING_GAME_TYPES = ("ai_ladder_ranked",)`,注释逐字写着
 *    「Exactly one, by design」。照稿子写会把人指去一个改不了段位的地方。
 *
 * ③ **「白方 · 贴目的一方」反了**(稿子那一行)。贴目是**黑方贴给白方**的 ——
 *    `core/game.py:372` 里黑棋的分数减去 komi,少的那一边是黑。白方是**收**的那一方。
 *
 * ## 「怎么落子」是**真开关**(2026-08-23 改回来的)
 *
 * 这一屏第一版把它画成了一格读数,理由写的是「全仓没有任何地方能让用户切」——
 * **那句话是错的**:做题屏早就有这颗开关。设备能不能(`isVisionEnabled`)和这一局想不想
 * 是两段,第一版把后一段抹掉了。现在两段都在:`utils/playInput.ts` 存偏好,
 * `KioskApp` 的 `PlayInputGuard` 和 `GamePage` 都认它。
 *
 * 选中的是**这一局实际会落在哪**(`onBoard`),不是偏好本身 —— 屏上那块盘画的是
 * 「按下按钮后真会出现的局面」,同一屏的控件不能说另一件事。
 */
const PvpLocalSetupPage = () => {
  const navigate = useNavigate();
  const location = useLocation();
  const { t } = useTranslation();
  const { token } = useAuth();
  const { updateSurface } = useCompanion();
  const { isVisionEnabled, loaded: visionLoaded } = useVision();
  const geometry = useGeometry();
  const { preflight } = geometry;

  // Board & rules
  const [boardSize, setBoardSize] = useState(19);
  const [rules, setRules] = useState<string>('chinese');

  // Player names — 留空就不写 SGF 的 PB/PW(`server.py:1093`),对局屏回落到「黑方 / 白方」
  // (`GameControlPanel.tsx:66`)。**不替用户编一个名字。**
  const [blackName, setBlackName] = useState('');
  const [whiteName, setWhiteName] = useState('');

  /* 让子与贴目是**一个**枚举 —— 见 `utils/setupOptions.ts`,和屏 02 同一份模型。
     两人面对面下,终局怎么算是开局前必须谈好的事,所以这一屏的推导条尤其要说清。 */
  const [handicapKey, setHandicapKey] = useState<HandicapKey>('even');
  const [freeKomi, setFreeKomi] = useState(FREE_KOMI_MAX);

  // Time control
  const [timeEnabled, setTimeEnabled] = useState(false);
  const [mainTime, setMainTime] = useState(0);
  const [byoyomiTime, setByoyomiTime] = useState(30);
  const [byoyomiPeriods, setByoyomiPeriods] = useState(3);

  // 提示音只留一把:读写全局 audioPrefs 的 sfx —— 和设置屏「落子音效」是同一把(v2 §4.1 / P9)。
  // 订阅而不是自存一份 state:两份状态迟早走散,走散的样子正是「屏上写着关、喇叭还在响」。
  const soundOn = useSyncExternalStore(subscribeAudioPref, () => readAudioPref('sfx'), () => true);

  /** 下拉弹层的宿主 —— 见 `components/setup/SetupPopoverHost.tsx`。 */
  const [railEl, setRailEl] = useState<HTMLDivElement | null>(null);

  const [loading, setLoading] = useState(false);
  const [checking, setChecking] = useState(false);
  const [calibrationOpen, setCalibrationOpen] = useState(false);
  const attempt = useRef({ active: true, request: 0, busy: false });
  useEffect(() => {
    const current = attempt.current;
    current.active = true;
    return () => { current.active = false; current.request += 1; };
  }, []);
  const leave = () => {
    attempt.current.request += 1;
    attempt.current.busy = false;
    navigate('/kiosk/play');
  };
  const [errorReason, setError] = useState<{ key: string; fallback: string } | { message: string } | null>(null);
  const error = errorReason ? 'key' in errorReason ? t(errorReason.key, errorReason.fallback) : errorReason.message : '';
  const [help, setHelp] = useState<'game' | 'players' | 'seat' | null>(null);
  const groupTitles = { game: t('setup:game_terms', '这局棋'), players: t('local:players', '对局双方'), seat: t('setup:seat', '怎么坐') };
  const sectionHead = (topic: keyof typeof groupTitles) => (
    <KioskSecLabel zh={groupTitles[topic]} action={
      <button type="button" className="local-setup-info" aria-label={`${groupTitles[topic]}${t('setup:help', '说明')}`}
        aria-haspopup="dialog" onClick={() => setHelp(topic)}><Icon name="info" /></button>
    } />
  );

  const timePresets = TIME_PRESETS(t);
  const currentTimeKey = !timeEnabled ? 'untimed' : mainTime === 0 ? 'byoOnly' : String(mainTime);
  const timeTrack = [...TIME_TRACK_ORDER].map((key) => timePresets.find((p) => p.key === key)!);
  const applyTimePreset = (key: string) => {
    const preset = timePresets.find((p) => p.key === key);
    if (!preset) return;
    setTimeEnabled(preset.enabled);
    setMainTime(preset.main);
    setByoyomiTime(preset.byo);
    setByoyomiPeriods(preset.periods);
  };


  // 三段:设备能不能 / 这一局想不想 / 实际落在哪。`bumpInput` 只是为了让偏好写进
  // localStorage 之后这一屏重算一次 —— 偏好不在 React state 里,它跨屏活着。
  const [inputTick, setInputTick] = useState(0);
  const playInput = useMemo(
    () => playInputState(visionLoaded === false || isVisionEnabled, boardSize),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- inputTick 就是「偏好刚被改过」这个信号
    [visionLoaded, isVisionEnabled, boardSize, inputTick],
  );
  const setPlayOnBoard = (next: boolean) => {
    writePlayOnBoard(next);
    setInputTick((n) => n + 1);
  };

  /* 换规则时顺手收拾让子:AI 赛规则只给分先(见 `handicapKeysFor`),
     不收拾的话 state 会停在一个这条规则下**不存在**的档上,
     屏上读数和可选项对不上,而送出去的仍是那个旧档。 */
  /* 换路数同理:13 路封到让 5 子、9 路封到让 4 子且没有倒贴。 */
  const pickSize = (next: number) => {
    setBoardSize(next);
    if (!handicapKeysFor(next, rules).includes(handicapKey)) setHandicapKey('even');
  };

  const pickRules = (next: string) => {
    setRules(next);
    if (!handicapKeysFor(boardSize, next).includes(handicapKey)) setHandicapKey('even');
  };

  const ruleLabels = RULE_LABEL(t);
  const handicapLabels = HANDICAP_LABEL(t);
  const terms = resolveGameTerms(rules, handicapKey, freeKomi);
  const compactKomi = terms.komi === 0
    ? t('setup:komi_none', '不贴目')
    : `${terms.komi > 0 ? t('setup:komi_black_pays', '黑贴') : t('setup:komi_white_pays', '白贴')} ${interpolate(t('setup:komi_points', '{n} 目'), { n: Math.abs(terms.komi) })}`;
  const ruleDef = RULES.find((r) => r.key === rules) ?? RULES[0];
  const pickKomi = handicapKey === 'free';
  const freeKomiOptions = FREE_KOMI_VALUES.map((v) => ({
    key: String(v),
    label: interpolate(t('setup:komi_points', '{n} 目'), { n: v }),
  }));
  const seatHint = playInput.available
    ? t('local:seat_hint_ready', '钟在玩家卡上倒数 · 读秒用完判超时负 · 不限时就只记谱')
    : playInput.reason === 'notNineteen'
      ? t('setup:seat_hint_not19', '这一局不是 19 路,只能下在屏幕上')
      : t('setup:seat_hint_uncalibrated', '这台机器没标定过摄像头,只能下在屏幕上');

  // Keep the original click's settings and return context while calibration is on screen.
  const captureStart = () => ({
    settings: {
      board_size: boardSize,
      rules: ruleDef.wire,
      handicap: terms.handicap,
      komi: terms.komi,
      black_name: blackName,
      white_name: whiteName,
      time_enabled: timeEnabled,
      main_time: mainTime,
      byo_length: byoyomiTime,
      byo_periods: byoyomiPeriods,
    },
    label: `${blackName || t('setup:black_side', '黑方')} vs ${whiteName || t('setup:white_side', '白方')}`,
    onBoard: playInput.onBoard,
    backState: backToState(location),
  });
  const pendingStart = useRef<ReturnType<typeof captureStart> | null>(null);

  const startGame = useCallback(async (intent: ReturnType<typeof captureStart>, resuming = false) => {
    if (attempt.current.busy) return;
    const request = ++attempt.current.request;
    attempt.current.busy = true;
    const current = () => attempt.current.active && attempt.current.request === request;
    let createdSession: string | null = null;
    let published = false;
    let checkingBoard = intent.onBoard;
    setError(null);
    setLoading(true);
    setChecking(checkingBoard);
    try {
      if (checkingBoard) {
        const result = await preflight();
        if (!current()) return;
        if (!result.ready) {
          if (!resuming && ['required', 'degraded', 'failed', 'cancelled'].includes(result.status.phase)) {
            pendingStart.current = intent;
            setCalibrationOpen(true);
          } else setError({ key: 'local:board_check_not_ready', fallback: '棋盘检查未就绪，请保持盘面稳定后重试' });
          return;
        }
      }
      checkingBoard = false;
      setChecking(false);
      const { session_id } = await API.createSession(token ?? undefined);
      createdSession = session_id;
      if (!current()) return;
      await API.gameSetup(session_id, 'pvp_local', intent.settings);
      if (!current()) return;
      writeActiveSession({
        kind: 'game',
        label: intent.label,
        route: `/kiosk/play/pvp/local/game/${session_id}`,
        ts: Date.now(),
        // 这一局下不下实体盘,开局这一刻定下(v2 §3.5):守卫和对局屏都读它,不再各自判断。
        onBoard: intent.onBoard,
      });
      published = true;
      void updateSurface({
        mode: 'go',
        route: `/kiosk/play/pvp/local/game/${session_id}`,
        session_id,
        intent: 'game_start',
      });
      navigate(`/kiosk/play/pvp/local/game/${session_id}`, { state: intent.backState });
    } catch (e) {
      if (current()) setError(checkingBoard
        ? { key: 'local:board_check_failed', fallback: '检查棋盘失败，请检查连接后重试' }
        : e instanceof Error ? { message: e.message } : { key: 'Failed to create game', fallback: '创建对局失败' });
    } finally {
      if (createdSession && !published) await API.deleteSession(createdSession).catch(() => undefined);
      if (current()) {
        attempt.current.busy = false;
        setLoading(false);
        setChecking(false);
      }
    }
  }, [preflight, token, navigate]);

  const handleStart = () => {
    if (attempt.current.busy) return;
    if (visionLoaded === false && playInput.onBoard) {
      setError({ key: 'local:device_check_pending', fallback: '正在读取设备状态，请稍后再试' });
      return;
    }
    void startGame(captureStart());
  };

  useEffect(() => {
    if (!calibrationOpen || !pendingStart.current || attempt.current.busy) return;
    const status = geometry.status;
    if (status.phase !== 'ready' || !status.session_calibrated || !status.capabilities.geometry_ready
      || !status.capabilities.recognition_ready || status.capabilities.model_ready === false) return;
    const intent = pendingStart.current;
    // Consume before preflight writes status or another ready poll can run this effect.
    pendingStart.current = null;
    void startGame(intent, true);
  }, [calibrationOpen, geometry.status, startGame]);

  const returnToSetup = () => {
    pendingStart.current = null;
    attempt.current.request += 1;
    attempt.current.busy = false;
    setLoading(false);
    setChecking(false);
    setError(null);
    setCalibrationOpen(false);
  };

  if (calibrationOpen) return <GeometryCalibrationScreen
      t={t}
    backLabel={t('local:return_setup', '返回设置')} onBack={returnToSetup}
    title={t('local:prestart_calibration', '先检查棋盘标定')}
    sub={error
      ? `${error}；${t('local:return_setup_retry', '请返回设置后重试')}`
      : loading ? t('local:entering_game', '正在进入对局…')
        : t('local:prestart_calibration_resume', '标定成功后自动进入对局；失败可重试，返回设置保留参数')}
    requireRecognition
  />;

  return (
    <div className="kiosk-layout-a local-setup-redesign" data-testid="pvp-local-setup-page">
      {/* 左栏 = 按下「开始对局」后真会出现的那个局面(规范 `:512`)。
          `color` 不传:这一屏没有「我执」那一次选择,见 `KioskSetupBoard` 的 prop 注释。 */}
      <KioskSetupBoard size={boardSize} handicap={terms.handicap} />

      {/* `data-su`:紧排 + 给弹层当定位原点。见 `components/setup/SetupPopoverHost.tsx`。 */}
      <div className="kiosk-rail" data-su="local" ref={setRailEl}>
        <SetupPopoverHost.Provider value={railEl}>
        <KioskPagebar
          testId="kiosk-setup-pagebar"
          backLabel={t('Back to play', '返回对弈')}
          onBack={leave}
          title={t('game:local_pvp', '本地对局')}
          sub={t('local:setup_face_to_face', '两人面对面')}
        />

        <KioskScrollZone className="setgrp-scroll">
          {/* ── 这局棋 ── 和屏 02 同一副件、同一份模型(`utils/setupOptions.ts`)。
              两个人面对面下,**终局怎么算是开局前必须谈好的事** —— 所以贴目在这一屏
              尤其要说得出口,而不是藏在一条轨的读数里。 */}
          <section className="setgrp" data-testid="setup-game-group">
            {sectionHead('game')}
            <div className="su-row">
              <SetupSelect
                testId="setup-size"
                label={t('setup:size', '路数')}
                value={String(boardSize)}
                options={[19, 13, 9].map((n) => ({
                  key: String(n),
                  label: interpolate(t('setup:size_n', '{n} 路'), { n }),
                }))}
                onChange={(k) => pickSize(Number(k))}
              />
              <SetupSelect
                testId="setup-rules"
                label={t('Rules', '规则')}
                value={rules}
                options={RULES.map((r) => ({ key: r.key, label: ruleLabels[r.key] }))}
                onChange={pickRules}
              />
              <SetupSelect
                testId="setup-handicap"
                label={t('Handicap', '让子')}
                value={handicapKey}
                columns={2}
                options={handicapKeysFor(boardSize, rules).map((k) => ({ key: k, label: handicapLabels[k] }))}
                onChange={(k) => setHandicapKey(k as HandicapKey)}
              />
            </div>
            <div className="su-row local-setup-terms-row">
              <SetupDerived
                testId="setup-komi"
                label={t('Komi', '贴目')}
                note={pickKomi
                  ? t('setup:komi_pick', '点此改贴目')
                  : t('setup:komi_derived', '随规则和让子定')}
                options={pickKomi ? freeKomiOptions : undefined}
                value={String(freeKomi)}
                onChange={pickKomi ? (k) => setFreeKomi(Number(k)) : undefined}
              >
                {compactKomi}
              </SetupDerived>
            </div>
          </section>

          {/* ── 对局双方 ── 压成一行两格。它是两个同类输入,不是两条并列的内容。
              留空就不写 SGF 的 PB/PW(`server.py:1093`),对局屏回落到「黑方 / 白方」。 */}
          <section className="setgrp" data-testid="setup-players-group">
            {sectionHead('players')}
            <div className="su-row su-row--2">
              <label className="su-cell su-cell--input">
                <span className="su-cell__k">
                  <span className="disc b" /> {t('setup:black_side', '黑方')} · {t('local:black_role_short', '先行')}
                </span>
                <input
                  className="su-cell__v su-nameinput"
                  data-testid="black-name-input"
                  aria-label={t('local:black_name', '黑方姓名')}
                  placeholder={t('local:tap_to_type', '点此输入')}
                  maxLength={16}
                  value={blackName}
                  onChange={(e) => setBlackName(e.target.value)}
                />
              </label>
              <label className="su-cell su-cell--input">
                {/* 稿子这一行写的是「贴目的一方」—— **反了**:贴目是黑方贴给白方的
                    (`core/game.py:372` 黑棋分数减 komi),白方是**收**的那一方。 */}
                <span className="su-cell__k">
                  <span className="disc w" /> {t('setup:white_side', '白方')} · {t('local:white_role_short', '后行')}
                </span>
                <input
                  className="su-cell__v su-nameinput"
                  data-testid="white-name-input"
                  aria-label={t('local:white_name', '白方姓名')}
                  placeholder={t('local:tap_to_type', '点此输入')}
                  maxLength={16}
                  value={whiteName}
                  onChange={(e) => setWhiteName(e.target.value)}
                />
              </label>
            </div>
          </section>

          {/* ── 怎么坐 ── 这一屏没有「我执」:两个人面对面,谁执黑是他们自己坐好的。
              空出来的那一格给落子提示音 —— 它是这一局的开关,和用时同级。 */}
          <section className="setgrp" data-testid="setup-seat-group">
            {sectionHead('seat')}
            <div className="su-row local-setup-seat-row">
              <SetupSelect
                testId="setup-input"
                label={t('setup:input_where', '落子')}
                value={playInput.onBoard ? 'board' : 'screen'}
                options={[
                  { key: 'screen', label: t('setup:on_screen', '屏幕') },
                  {
                    key: 'board',
                    label: t('setup:on_board', '实体盘'),
                    disabled: !playInput.available,
                    reason: playInput.reason === 'notNineteen'
                      ? t('setup:board_only_19', '盘上那块是 19 路')
                      : t('setup:board_not_ready', '没标定过摄像头'),
                  },
                ]}
                onChange={(k) => setPlayOnBoard(k === 'board')}
              />
              <SetupSelect
                testId="setup-clock"
                label={t('Time Control', '用时')}
                value={currentTimeKey}
                columns={2}
                options={timeTrack.map((p) => ({ key: p.key, label: p.label }))}
                onChange={applyTimePreset}
              />
              <SetupSelect
                testId="setup-sound"
                label={t('local:move_sound_short', '落子音')}
                /* develop 的 939165a4 把落子音从本页的 `confirmSound`
                   (localStorage `kioskPlaySound`)换成了共享的 `audioPrefs` ——
                   屏上这一格和「设置 · 声音」必须是同一把开关,不是两把。
                   本轮改的是控件形态,那把开关照旧。 */
                value={soundOn ? 'on' : 'off'}
                options={[
                  { key: 'on', label: t('On', '开') },
                  { key: 'off', label: t('Off', '关') },
                ]}
                onChange={(k) => writeAudioPref('sfx', k === 'on')}
              />
            </div>
            <p className="su-hint" data-testid="setup-seat-hint">{!playInput.available ? seatHint : null}</p>
          </section>
        </KioskScrollZone>

        {/* 出错横幅在滚动区**外面** —— 它说的是「刚才那次开局失败了」,跟着设置滚走就等于没说。 */}
        {error && <Alert severity="error" sx={{ mb: 1 }}>{error}</Alert>}

        <button
          type="button"
          className="kiosk-primary-action"
          data-testid="local-start-action"
          disabled={loading}
          onClick={handleStart}
        >
          <Icon name="caret-right" filled />
          {checking ? t('local:checking_board', '检查棋盘…') : loading ? t('Creating...', '创建中...') : t('setup:start', '开始对局')}
        </button>
        <Dialog open={help !== null} onClose={() => setHelp(null)} aria-labelledby="local-setup-help-title"
          aria-describedby="local-setup-help-content" className="local-setup-help" maxWidth="sm" fullWidth>
          <DialogTitle id="local-setup-help-title">{help && groupTitles[help]}</DialogTitle>
          <DialogContent id="local-setup-help-content">
            {help === 'game' && <p>{t('local:terms_help', '两人下棋前请谈妥路数、规则、让子和贴目。先行方及贴目方向以当前设置为准；开局后不可更改。')}</p>}
            {help === 'players' && <p>{t('local:names_hint', '留空就记成「黑方 / 白方」,不编名字')}</p>}
            {help === 'seat' && <>
              <p>{t('local:input_help', '实体盘仅支持已标定的 19 路；屏幕落子时直接点棋盘，双方在各自一侧确认。')}</p>
              <p>{seatHint}</p>
              <p className="setnote" data-testid="setup-note">
                {/* 两句话两个 key(原来是十个片段)。强调用 `<b>` 标记,位置由译者定。 */}
                {emphasized(t(
                  'local:note3_line1',
                  '屏上<b>不给提示和形势判断</b>;双方各停一手后<b>自动数子</b>，死活按引擎判断。',
                ))}
                <br />
                {emphasized(t(
                  'local:note3_line2',
                  '这一局<b>只留档，不动段位</b>；中途退出<b>不存谱</b>。',
                ))}
              </p>

            </>}
          </DialogContent>
          <DialogActions><Button onClick={() => setHelp(null)}>{t('Close', '关闭')}</Button></DialogActions>
        </Dialog>
        </SetupPopoverHost.Provider>
      </div>
    </div>
  );
};

export default PvpLocalSetupPage;
