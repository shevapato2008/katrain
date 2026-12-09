import { knownRank, presentPlayerRank } from '../utils/playerRank';
import { memo, useState, useEffect, useLayoutEffect, useMemo, useCallback, useRef } from 'react';
import { useParams, useLocation } from 'react-router-dom';
import { Button, Dialog, DialogActions, DialogContent, DialogTitle, Typography } from '@mui/material';

import { useTranslation } from '../../hooks/useTranslation';
import { useSound } from '../../hooks/useSound';
import { translateResult } from '../../utils/resultTranslation';
import { type BaipuCaptureErrorReason,
  BaipuAPI, cacheKifuMeta, forgetSgf, getCachedKifuMeta,
  canonToGtp, type BaipuKifuMeta, type BaipuStep, type BaipuMeta, type BaipuGeometryCorrection,
} from '../../api/baipuApi';
import { KifuAPI } from '../../api/kifuApi';
import type { KifuAlbumDetail } from '../../types/kifu';
import { formatKifuRank } from '../../utils/rank';
import { LedAPI, type LedColor } from '../../api/ledApi';
import { LED_HEX } from '../constants/ledColors';
import { replayBaipuMatrix, replayBaipuSteps } from '../../utils/baipuReplay';
import { GoBoardSvg } from '../shell/GoBoardSvg';
import { colsFor, rowsFor } from '../shell/goBoard';
import { Icon } from '../shell/icons';
import { KioskActions, type KioskAction } from '../shell/KioskActions';
import { KioskFold } from '../shell/KioskFold';
import { KioskPagebar } from '../shell/KioskPagebar';
import { PlayerCardSurface } from '../shell/PlayerCardSurface';
import { useBackTo } from '../hooks/useBackTo';
import { driftLine } from '../utils/baipuDrift';
import { playShutter } from '../utils/baipuShutter';
import { interpolate } from '../utils/interpolate';
import { useAuth } from '../../context/AuthContext';
import { kioskActivityStorage } from '../storage/kioskActivityStorage';
import { useOptionalVision } from '../context/VisionContext';
import { useOptionalGeometry } from '../context/GeometryContext';
import { useVisionSync } from '../hooks/useVisionSync';
import { usePhysicalBaipu, type NextStone } from '../hooks/usePhysicalBaipu';
import { useBaipuHint } from '../hooks/useBaipuHint';
import { useBaipuSessionHistory } from '../hooks/useBaipuSessionHistory';
import './baipuReviewed.css';

const stoneToLedColor = (c: 'B' | 'W'): LedColor => (c === 'B' ? 'black' : 'white');
/** 目差带符号、一位小数;先舍入再判号,-0.04 不会印成「-0.0」。 */
const signed = (x: number) => { const v = Math.round(x * 10) / 10; return `${v > 0 ? '+' : ''}${v.toFixed(1)}`; };

const savedFilename = (path?: string): string | null => {
  if (!path) return null;
  return path.split(/[\\/]/).filter(Boolean).at(-1) ?? null;
};

const finalResultLabel = (result: string | undefined, rules: string | undefined, t: (key: string, fallback?: string) => string): string => {
  const raw = result?.trim();
  if (!raw) return t('review:no_result_line', '谱里没写结果');
  if (/^(void|\?)$/i.test(raw)) return t('review:void_result', '这盘没有判出胜负');
  const finish = raw.match(/^([BW])\+(R(?:esign(?:ation)?)?|T(?:ime)?)$/i);
  const chineseFinish = raw.match(/^(黑|白)(?:棋)?(中盘|超时)胜$/);
  if (finish || chineseFinish) {
    const side = (finish ? finish[1].toUpperCase() === 'B' : chineseFinish?.[1] === '黑') ? 'black' : 'white';
    const ending = (finish ? /^R/i.test(finish[2]) : chineseFinish?.[2] === '中盘') ? 'resign' : 'timeout';
    const fallback = side === 'black'
      ? ending === 'resign' ? '黑棋中盘胜' : '黑棋超时胜'
      : ending === 'resign' ? '白棋中盘胜' : '白棋超时胜';
    return t(`game:${side}_wins_${ending}`, fallback);
  }
  return translateResult(raw, t, rules);
};

type Phase = 'loading' | 'guiding' | 'done' | 'error';
type ManualStage = 'entry' | 'pre' | 'place' | 'post' | 'settled';
const needsPlacement = (step: BaipuStep | undefined) => !!step && (step.requires_placement ?? (step.kind !== 'pass' && step.kind !== 'clear'));
const firstStage = (step: BaipuStep | undefined): ManualStage => step?.pre_removed?.length ? 'pre' : needsPlacement(step) ? 'place' : step?.removed.length ? 'post' : 'settled';

/** 右栏此刻在说哪一件事。**互斥且有序** —— 见页面头注那张优先级表。 */
type Mood = 'guiding' | 'removal' | 'failed' | 'done' | 'setup' | 'trying' | 'hint';
/** pcard 的色:待摆 / 支招 = turn,该拿走 / 把盘面摆对 = removal(蓝,和蓝灯同色),试下 = 无色。 */
const PCARD_CLASS: Record<Mood, string> = {
  guiding: 'turn', hint: 'turn', removal: 'removal', setup: 'removal', failed: 'failed', done: 'done', trying: '',
};

/** Physical replay uses backend instructions without applying Go rules in the browser.
 * Camera, operator confirmation and collection keep the cursor on the last fully
 * completed operation through pre-removal, placement and post-removal. Trial and
 * hints pause recognition; resume/undo restore the completed authoritative board.
 * The shared 19x19 board/rail geometry and red/green/blue LED meanings are unchanged.
 */
function parseKifuAlbumId(source: string): number | null {
  const match = /^kifu_(\d+)$/.exec(source);
  if (!match) return null;
  const id = Number(match[1]);
  return Number.isSafeInteger(id) && id > 0 ? id : null;
}

function toBaipuKifuMeta(
  album: Pick<
    KifuAlbumDetail,
    | 'id'
    | 'display_player_black'
    | 'display_player_white'
    | 'player_black'
    | 'player_white'
    | 'display_black_rank'
    | 'display_white_rank'
    | 'black_rank'
    | 'white_rank'
  >,
  lang: string,
): BaipuKifuMeta {
  return {
    album_id: album.id,
    lang,
    display_player_black: album.display_player_black,
    display_player_white: album.display_player_white,
    player_black: album.player_black,
    player_white: album.player_white,
    display_black_rank: album.display_black_rank,
    display_white_rank: album.display_white_rank,
    black_rank: album.black_rank,
    white_rank: album.white_rank,
  };
}

function matchesKifuAlbum(meta: BaipuKifuMeta | null | undefined, albumId: number | null): meta is BaipuKifuMeta {
  return albumId !== null && meta != null && (meta.album_id == null || meta.album_id === albumId);
}

const BaipuSessionPage = ({ collect }: { collect: boolean }) => {
  const { source = '' } = useParams();
  const location = useLocation();
  const { t, lang = 'cn' } = useTranslation();
  const { play: playSound } = useSound();
  // 返回 / 退出 / 完成都去**打开这一屏的那一页**(2026-09-22):棋谱屏导入、棋谱详情「摆这一局」
  // 返回原来的棋谱或报告页；直接输入 URL 时默认回棋谱屏。
  const back = useBackTo('/kiosk/kifu');
  const backLabel = (location.state as { backLabel?: string } | null)?.backLabel ?? t('baipu:back_kifu', '棋谱');
  const { user, isGuest, isLoading } = useAuth();
  const identityKey = user?.uuid ?? null;
  const navState = location.state as {
    sgf?: string;
    name?: string;
    baipuIdentity?: string;
    kifuMeta?: BaipuKifuMeta;
  } | null;
  const history = useBaipuSessionHistory({ source, navigation: navState });
  const store = useMemo(
    () => kioskActivityStorage(isLoading || isGuest ? null : identityKey, isGuest),
    [isLoading, isGuest, identityKey],
  );
  const effectiveSource = history.record?.source_id ?? source;
  const kifuAlbumId = useMemo(() => parseKifuAlbumId(effectiveSource), [effectiveSource]);
  const [liveKifuMeta, setLiveKifuMeta] = useState<{
    source: string;
    lang: string;
    meta: BaipuKifuMeta;
  } | null>(null);

  useEffect(() => {
    if (isLoading || kifuAlbumId == null) return;
    let cancelled = false;
    const controller = new AbortController();
    const targetSource = effectiveSource;
    const targetLang = lang;
    KifuAPI.getAlbum(kifuAlbumId, targetLang, controller.signal)
      .then((album) => {
        if (cancelled || controller.signal.aborted || !album) return;
        const nextMeta = toBaipuKifuMeta(album, targetLang);
        setLiveKifuMeta({ source: targetSource, lang: targetLang, meta: nextMeta });
        cacheKifuMeta(targetSource, nextMeta, store);
      })
      .catch(() => {
        // 离线或 Kifu 服务不可达时不阻断摆谱主路径
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [effectiveSource, kifuAlbumId, lang, store, isLoading]);

  const navKifuMeta = matchesKifuAlbum(navState?.kifuMeta, kifuAlbumId) ? navState!.kifuMeta : null;
  const cachedKifuMeta = useMemo(() => {
    if (kifuAlbumId == null) return null;
    const cached = getCachedKifuMeta(effectiveSource, store);
    return matchesKifuAlbum(cached, kifuAlbumId) ? cached : null;
  }, [effectiveSource, kifuAlbumId, store, lang]);

  const resolvedKifuMeta =
    liveKifuMeta && liveKifuMeta.source === effectiveSource && liveKifuMeta.lang === lang
      ? liveKifuMeta.meta
      : navKifuMeta ?? cachedKifuMeta;

  const [phase, setPhase] = useState<Phase>('loading');
  // ⚠️ `null` = 没失败;`''` = 失败了但服务端没给话。**存的不是译文**(见 `driftLine` 那段)。
  const [loadError, setLoadError] = useState<string | null>(null);
  /** 读到的谱不是 19 路时记下它的路数。实体盘和灯阵只有 19 路。 */
  const [wrongSize, setWrongSize] = useState<number | null>(null);
  const [captureError, setCaptureError] = useState<string | null>(null);
  /** 几何失效那一种「再按一次」永远不会成 —— 屏上得说另一句话。见 `BaipuCaptureErrorReason`。 */
  const [captureReason, setCaptureReason] = useState<BaipuCaptureErrorReason>('other');
  const [drift, setDrift] = useState<BaipuGeometryCorrection | null>(null);
  const [steps, setSteps] = useState<BaipuStep[]>([]);
  const [boardSize, setBoardSize] = useState(19);
  const [meta, setMeta] = useState<BaipuMeta | null>(null);
  const [k, setK] = useState(0);                       // 已经摆到实体盘上的手数
  const [exitOpen, setExitOpen] = useState(false);
  const [railTab, setRailTab] = useState<'moves' | 'info'>('moves');
  const [showMoveNumbers, setShowMoveNumbers] = useState(false);
  const [undoOpen, setUndoOpen] = useState(false);
  const [resumePrompt, setResumePrompt] = useState<number | null>(null);
  const [ledOk, setLedOk] = useState<boolean | null>(null);
  const [capturePending, setCapturePending] = useState(false);
  const [captureDisabled, setCaptureDisabled] = useState(false);
  const [frameCount, setFrameCount] = useState(0);
  const [latestSavedFile, setLatestSavedFile] = useState<string | null>(null);
  const [overwriteExisting, setOverwriteExisting] = useState(false);
  const initialCapturedRef = useRef(false);
  const mountedRef = useRef(true);
  const nowRef = useRef<HTMLSpanElement | null>(null);

  const [manualOverride, setManualOverride] = useState(false);
  const [manualAction, setManualAction] = useState<{ k: number; stage: ManualStage } | null>(null);
  const [reconcileRevision, setReconcileRevision] = useState(0);
  const loadGeneration = useRef(0);
  const cursorRef = useRef(0);
  const sgf = history.sgf;
  const pageLedTail = useRef<Promise<void>>(Promise.resolve());
  const writePageLeds = useCallback((work: () => Promise<{ connected: boolean }>) => {
    const generation = loadGeneration.current;
    pageLedTail.current = pageLedTail.current.then(async () => {
      if (!mountedRef.current || generation !== loadGeneration.current) return;
      try {
        const result = await work();
        if (mountedRef.current && generation === loadGeneration.current) setLedOk(result.connected);
      } catch { if (mountedRef.current && generation === loadGeneration.current) setLedOk(false); }
    });
    return pageLedTail.current;
  }, []);

  useEffect(() => {
    const generation = ++loadGeneration.current;
    let cancelled = false;
    setPhase('loading'); setLoadError(null); setWrongSize(null); setSteps([]); setMeta(null);
    setK(0); cursorRef.current = 0; setResumePrompt(null); setManualOverride(false); setManualAction(null);
    setCapturePending(false); setCaptureError(null); setFrameCount(0); setLatestSavedFile(null);
    initialCapturedRef.current = false;
    void writePageLeds(() => LedAPI.clear());
    if (!sgf) return () => { cancelled = true; };
    BaipuAPI.load({ sgf })
      .then(async (resp) => {
        if (cancelled || generation !== loadGeneration.current) return;
        if (resp.board_size !== 19) {
          forgetSgf(source, store);
          if (effectiveSource !== source) forgetSgf(effectiveSource, store);
          setWrongSize(resp.board_size); setPhase('error'); return;
        }
        const progress = await history.open(resp.steps.length);
        if (cancelled || generation !== loadGeneration.current) return;
        setSteps(resp.steps); setBoardSize(resp.board_size); setMeta(resp.meta);
        setManualAction({ k: 0, stage: 'entry' });
        if (progress && progress.k > 0) setResumePrompt(Math.min(progress.k, resp.steps.length));
        setPhase(resp.steps.length ? 'guiding' : 'done');
      })
      .catch((error: Error) => {
        if (cancelled || generation !== loadGeneration.current) return;
        setLoadError(error.message); setPhase('error');
      });
    return () => { cancelled = true; };
  }, [sgf, source, store, history.open, writePageLeds]);

  const currentStep: BaipuStep | undefined = steps[k];
  const isPlaceable = needsPlacement(currentStep);
  const manualStage = manualAction?.k === k ? manualAction.stage : firstStage(currentStep);
  const commitCursor = useCallback((next: number, save = true) => {
    cursorRef.current = next; setK(next);
    setManualAction(null); setCaptureError(null);
    setPhase(next >= steps.length ? 'done' : 'guiding');
    if (save) void history.save(next);
  }, [history.save, steps.length]);
  const advance = useCallback(() => {
    if (cursorRef.current >= steps.length) return;
    commitCursor(cursorRef.current + 1);
  }, [commitCursor, steps.length]);
  const onMatched = useCallback(() => {
    playSound('stone'); advance();
  }, [playSound, advance]);

  // ── 三路判据 ── 照抄屏 14 物理盘开关(`TsumegoProblemPage` 那段):识别就绪 **不含**「本次开机确认过几何」,
  // 盒子一重启它就是真而几何是 required ⇒ 几何要单独判。没有 Provider(单测)= 没有摄像头 = 手动兜底。
  const vision = useOptionalVision();
  const geometry = useOptionalGeometry();
  const visionStatus = vision?.visionStatus;
  const geoStatus = geometry?.status;
  const statusKnown = vision?.loaded !== false && geometry?.loaded !== false;
  const geometryConfirmed = !geoStatus || geoStatus.phase === 'disabled'
    || (geoStatus.phase === 'ready' && geoStatus.session_calibrated && geoStatus.capabilities.geometry_ready);
  const cameraReady = !!visionStatus?.enabled && visionStatus.recognitionReady && geometryConfirmed;
  const camera = !collect && cameraReady && !manualOverride;
  const manual = !collect && statusKnown && (!cameraReady || manualOverride);
  // 手动兜底那句「为什么没用摄像头」。几何两种要多说一句去哪儿修。
  const geoPhase = geoStatus?.phase;
  const camWhy: { text: string; calib: boolean } | null = !manual ? null
    : manualOverride ? { text: t('baipu:operator_manual', '已切换为手动确认'), calib: false }
      : !visionStatus?.enabled ? { text: t('baipu:cam_none', '没接摄像头'), calib: false }
      : !geometryConfirmed
        ? geoPhase === 'degraded' || geoPhase === 'failed'
          ? { text: t('baipu:cam_geo_drift', '棋盘标定已失效'), calib: true }
          : { text: t('baipu:cam_geo_confirm', '棋盘还没标定'), calib: true }
        : { text: t('baipu:cam_connecting', '正在连接摄像头'), calib: false };

  const [tryingRaw, setTrying] = useState(false);
  // 试下只在摄像头态、没摆完时成立 —— 摄像头中途掉了,不留一个手动态里看不见也关不掉的「试下中」。
  const trying = tryingRaw && camera && phase !== 'done';
  const sessionIdentity = `${identityKey ?? (isGuest ? 'guest' : 'unresolved')}:${source}:${sgf ?? ''}`;
  const hint = useBaipuHint({ steps, k, boardSize, meta, sessionKey: sessionIdentity });
  useEffect(() => { setTrying(false); }, [sessionIdentity]);

  const visionSync = useVisionSync(null, undefined, undefined, true, { publishEvents: 'none' });
  const nextStone: NextStone | null = useMemo(() => {
    if (!isPlaceable || !currentStep || currentStep.row == null || currentStep.col == null || !currentStep.color) return null;
    return { row: currentStep.row, col: currentStep.col, color: currentStep.color === 'B' ? 1 : 2 };
  }, [isPlaceable, currentStep]);
  const visionBoard = useMemo(() => replayBaipuMatrix(steps, k, boardSize), [steps, k, boardSize]);
  const physical = usePhysicalBaipu({
    enabled: camera && phase === 'guiding' && resumePrompt === null,
    visionConnected: visionSync.connected,
    syncEvents: visionSync.syncEvents,
    subscribeVisionEvents: visionSync.subscribe,
    identity: `${identityKey ?? (isGuest ? 'guest' : 'unresolved')}:${source}`,
    revision: reconcileRevision,
    k,
    step: currentStep,
    nextStep: steps[k + 1],
    board: visionBoard,
    next: nextStone,
    paused: trying || hint.open,
    hintLeds: hint.leds,
    onMatched,
  });

  const doCapture = useCallback(
    async (moveIndex: number) => {
      if (!sgf) return;
      const generation = loadGeneration.current;
      setCapturePending(true);
      setCaptureError(null);
      await pageLedTail.current;
      if (!mountedRef.current || generation !== loadGeneration.current) return;
      const out = await BaipuAPI.capture({
        game_id: source, move_index: moveIndex, sgf,
        overwrite_existing: overwriteExisting || undefined,
      });
      if (!mountedRef.current || generation !== loadGeneration.current) return;
      setCapturePending(false);
      if (out.kind === 'error') { setCaptureError(out.message); setCaptureReason(out.reason); return; }
      if (out.kind === 'disabled') setCaptureDisabled(true);
      if (out.kind === 'ok') {
        const filename = savedFilename(out.result.path);
        if (filename) setLatestSavedFile(filename);
        setDrift(out.result.geometry_correction ?? null);
        setFrameCount((c) => c + 1);
        playShutter();   // 拍完才响 —— 它是「可以摆下一颗了」的信号
      }
      advance();
    },
    [sgf, source, overwriteExisting, advance],
  );

  // 开局那一帧(空盘 + 全灯):尽力而为,失败不拦路。**只有采集态拍。**
  useEffect(() => {
    if (collect && manualStage !== 'entry' && phase === 'guiding' && k === 0 && resumePrompt === null && !initialCapturedRef.current && sgf && steps.length > 0) {
      initialCapturedRef.current = true;
      setCapturePending(true);
      const generation = loadGeneration.current;
      pageLedTail.current.then(() => {
        if (!mountedRef.current || generation !== loadGeneration.current) return null;
        return BaipuAPI.capture({ game_id: source, move_index: -1, sgf, overwrite_existing: overwriteExisting || undefined });
      })
        .then((out) => {
          if (!out || !mountedRef.current || generation !== loadGeneration.current) return;
          if (out.kind === 'disabled') { setCaptureDisabled(true); return; }
          if (out.kind !== 'ok') return;
          const filename = savedFilename(out.result.path);
          if (filename) setLatestSavedFile(filename);
          setFrameCount((c) => c + 1);
        })
        .catch(() => undefined)
        .finally(() => { if (mountedRef.current && generation === loadGeneration.current) setCapturePending(false); });
    }
  }, [collect, phase, k, manualStage, resumePrompt, sgf, source, steps.length, overwriteExisting]);

  // Only operations with no placement or removals can advance without an operator.
  // Camera mode also requires entry verification, so its reducer owns this path.
  useEffect(() => {
    if (camera || resumePrompt !== null || phase !== 'guiding' || !currentStep || manualStage !== 'settled' || captureError !== null || capturePending) return;
    const timer = window.setTimeout(() => { if (collect) void doCapture(k); else advance(); }, 500);
    return () => window.clearTimeout(timer);
  }, [camera, resumePrompt, phase, currentStep, manualStage, captureError, capturePending, collect, doCapture, k, advance]);

  const removalStage = !camera && (manualStage === 'pre' || manualStage === 'post');
  const removalPoints = useMemo(() => manualStage === 'pre' ? currentStep?.pre_removed ?? [] : currentStep?.removed ?? [], [manualStage, currentStep]);

  // During collection the capture endpoint owns LEDs through frame exposure.
  // Every earlier page LED request settles before capture is issued.
  useEffect(() => {
    if (!statusKnown || camera || capturePending) return;
    void writePageLeds(() => {
      if (hint.open) return hint.leds.length ? LedAPI.points(hint.leds) : LedAPI.clear();
      if (phase === 'guiding' && manualStage === 'place' && currentStep?.row != null && currentStep.col != null && currentStep.color) {
        return LedAPI.point({ row: currentStep.row, col: currentStep.col, color: stoneToLedColor(currentStep.color) });
      }
      if (phase === 'guiding' && removalStage) return LedAPI.points(removalPoints.map(p => ({ ...p, color: 'remove' as LedColor })));
      return LedAPI.clear();
    });
  }, [statusKnown, camera, capturePending, hint.open, hint.leds, phase, currentStep, manualStage, removalStage, removalPoints, writePageLeds]);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; LedAPI.clear().catch(() => undefined); };
  }, []);

  // Keep complete rows and the latest placed move visible when the rail changes height.
  const layoutMetricsRef = useRef<{ rowHeight: number; padding: number; visibleRows: number; maxHeight: string } | null>(null);
  useLayoutEffect(() => {
    const body = nowRef.current?.closest<HTMLElement>('.mvrows');
    const fold = body?.closest<HTMLElement>('.kiosk-fold');
    if (!body || !fold) return;
    const measureAndApply = () => {
      const head = fold.querySelector<HTMLElement>('.kiosk-fold__head');
      const rowHeight = nowRef.current?.getBoundingClientRect().height ?? 0;
      const available = fold.clientHeight - (head?.offsetHeight ?? 0);
      if (!rowHeight || available < rowHeight) return;
      const style = getComputedStyle(body);
      const padding = parseFloat(style.paddingTop) + parseFloat(style.paddingBottom);
      const visibleRows = Math.max(1, Math.floor((available - padding) / rowHeight));
      const maxHeight = `${visibleRows * rowHeight + padding}px`;
      layoutMetricsRef.current = { rowHeight, padding, visibleRows, maxHeight };
      if (body.style.maxHeight !== maxHeight) body.style.maxHeight = maxHeight;
      body.scrollTop = Math.max(0, (Math.floor((k - 1) / 2) - visibleRows + 1) * rowHeight);
    };
    const cached = layoutMetricsRef.current;
    if (cached && body.style.maxHeight === cached.maxHeight) {
      body.scrollTop = Math.max(0, (Math.floor((k - 1) / 2) - cached.visibleRows + 1) * cached.rowHeight);
    } else {
      measureAndApply();
    }
    const observer = new ResizeObserver(measureAndApply);
    observer.observe(fold);
    return () => observer.disconnect();
  }, [k, phase, railTab]);

  const manualLeds = () => {
    if (removalStage) return LedAPI.points(removalPoints.map(p => ({ ...p, color: 'remove' as LedColor })));
    if (manualStage === 'place' && nextStone) return LedAPI.point({ ...nextStone, color: nextStone.color === 1 ? 'black' : 'white' });
    return LedAPI.clear();
  };
  const relight = () => {
    if (camera) { physical.relight(); return; }
    if (capturePending) return;
    void writePageLeds(() => hint.open ? (hint.leds.length ? LedAPI.points(hint.leds) : LedAPI.clear()) : manualLeds());
  };
  const finishManual = () => {
    setManualAction({ k, stage: 'settled' });
    if (collect) void doCapture(k); else advance();
  };
  const handleConfirm = () => {
    if (!currentStep || capturePending) return;
    if (manualStage === 'entry') {
      if (collect && k === 0 && !initialCapturedRef.current) setCapturePending(true);
      setManualAction({ k, stage: firstStage(currentStep) }); return;
    }
    if (manualStage === 'pre') {
      setManualAction({ k, stage: isPlaceable ? 'place' : currentStep.removed.length ? 'post' : 'settled' }); return;
    }
    if (manualStage === 'place' && currentStep.removed.length) { setManualAction({ k, stage: 'post' }); return; }
    finishManual();
  };
  const handleUndo = () => {
    setUndoOpen(false); setCaptureError(null);
    const unfinished = camera ? physical.phase === 'setup' || physical.stage === 'post' || !!currentStep?.pre_removed?.length
      : manualStage === 'pre' || manualStage === 'post' || manualStage === 'entry' || manualAction?.k === k;
    const next = unfinished ? k : Math.max(0, k - 1);
    commitCursor(next, next !== k);
    setManualAction({ k: next, stage: 'entry' }); setReconcileRevision(v => v + 1);
  };
  const useManual = () => {
    setManualOverride(true); setTrying(false); hint.close();
    setManualAction({ k, stage: 'entry' }); setReconcileRevision(v => v + 1);
  };
  const resolveHistory = async (strategy: 'use_cloud' | 'keep_local') => {
    const generation = loadGeneration.current;
    const record = await history.resolve(strategy);
    if (!record || !mountedRef.current || generation !== loadGeneration.current) return;
    if (!Number.isInteger(record.k) || record.k < 0 || record.k > steps.length || record.total !== steps.length) return;
    setTrying(false); hint.close(); commitCursor(record.k, false); setResumePrompt(null);
    setManualAction({ k: record.k, stage: 'entry' }); setReconcileRevision(v => v + 1);
  };

  // ── 盘面:笨播放器,一条气都不算 ──
  const activeStage = camera ? physical.stage : manualStage;
  const board = useMemo(() => {
    if (phase !== 'guiding' || !currentStep || activeStage === 'entry') return replayBaipuSteps(steps, k, boardSize);
    if (activeStage === 'pre' || activeStage === 'place') {
      // Display only the authoritative pre-cleared intermediate position.
      return replayBaipuSteps([...steps.slice(0, k), { ...currentStep, row: null, col: null, color: null, removed: [] }], k + 1, boardSize);
    }
    if (activeStage === 'post') return replayBaipuSteps([...steps.slice(0, k), { ...currentStep, removed: [] }], k + 1, boardSize);
    return replayBaipuSteps(steps, k, boardSize);
  }, [steps, k, boardSize, phase, currentStep, activeStage]);
  const ghost = useMemo(() => {
    // 试下 / 支招开着时不画:那时盘上的主角是人自己的推演 / AI 的候选,不是谱上的下一手。
    if (trying || hint.open) return [];
    if (phase !== 'guiding' || !currentStep || !isPlaceable || (camera ? physical.stage === 'pre' || physical.stage === 'post' : manualStage !== 'place')) return [];
    if (currentStep.row == null || currentStep.col == null) return [];
    return [canonToGtp(currentStep.row, currentStep.col, boardSize)];
  }, [trying, hint.open, phase, currentStep, boardSize, isPlaceable, camera, physical.stage, manualStage]);
  // 摄像头态「把盘面摆对」时多出来的子(蓝灯闪的那几颗)。恰好是下一手的那一颗是对的,不圈。
  const setupExtra = useMemo(() => {
    if (!camera || physical.phase !== 'setup') return [];
    return physical.extra.filter(([r, c, v]) => !(physical.stage !== 'post' && nextStone && nextStone.row === r && nextStone.col === c && nextStone.color === v));
  }, [camera, physical.phase, physical.stage, physical.extra, nextStone]);
  const removeMarks = useMemo(() => setupExtra.map(([r, c]) => canonToGtp(r, c, boardSize)), [setupExtra, boardSize]);
  const hintMarks = useMemo(
    () => (hint.open ? hint.rows.map((r) => r.move).filter((m) => m.toLowerCase() !== 'pass') : []),
    [hint.open, hint.rows],
  );
  const atari = useMemo(() => {
    if (!removalStage || !currentStep) return [];
    return removalPoints.map((p) => canonToGtp(p.row, p.col, boardSize));
  }, [removalStage, removalPoints, currentStep, boardSize]);

  const nextColor = currentStep?.color ?? null;
  const ghostAt = ghost[0];
  const pendingStone = useMemo(
    () => (ghostAt && nextColor ? { at: ghostAt, color: nextColor } : undefined),
    [ghostAt, nextColor],
  );
  const coord = currentStep?.row != null && currentStep.col != null
    ? canonToGtp(currentStep.row, currentStep.col, boardSize) : null;

  // 着法表:一行一个回合(黑 / 白)。
  const rows = useMemo(() => {
    const out: { n: number; b: string | null; w: string | null; bAt: number; wAt: number }[] = [];
    steps.forEach((s, i) => {
      if (s.kind === 'setup' || s.kind === 'clear') return;
      const label = s.row != null && s.col != null ? canonToGtp(s.row, s.col, boardSize) : null;
      const tail = out[out.length - 1];
      if (s.color === 'B' || !tail || tail.w !== null) out.push({ n: out.length + 1, b: null, w: null, bAt: -1, wAt: -1 });
      const cur = out[out.length - 1];
      if (s.color === 'W') { cur.w = label; cur.wAt = i; } else { cur.b = label; cur.bAt = i; }
    });
    return out;
  }, [steps, boardSize]);

  const drifted = driftLine(drift);
  const driftText = drifted && {
    corrected: t('baipu:drift_corrected', '棋盘动过，已自动校正'),
    stale: t('baipu:drift_stale', '这一帧没能重新校正，沿用了上次的几何'),
    frozen: t('baipu:drift_frozen', '几何没有校正过'),
  }[drifted.key];
  const driftWord = drifted && {
    corrected: t('baipu:drift_word_corrected', '已校正'),
    stale: t('baipu:drift_word_stale', '沿用上次'),
    frozen: t('baipu:drift_word_frozen', '未校正'),
  }[drifted.key];

  const title = history.name
    ?? (meta ? `${meta.player_black || t('baipu:black', '黑方')} vs ${meta.player_white || t('baipu:white', '白方')}` : t('baipu:title', '摆谱'));

  // ── 读不到 / 还在读 ──
  if ((!sgf && !history.loading) || phase === 'error') {
    return (
      <div className="kiosk-layout-b" data-testid="baipu-session-page">
        <KioskPagebar
          testId="baipu-pagebar"
          backLabel={backLabel}
          onBack={back}
          title={t('baipu:title', '摆谱')}
        />
        <div className="empty" data-testid="baipu-load-error">
          {wrongSize !== null ? (
            <>
              <h4>{interpolate(t('baipu:wrong_size', '这是 {n} 路的谱，摆不了'), { n: wrongSize })}</h4>
              <p>{t('baipu:wrong_size_hint', '实体盘和灯都是 19 路的 —— 别的路数摆上去每一颗都会错位。')}</p>
            </>
          ) : (
            <>
              <h4>{sgf ? t('baipu:load_failed', '没读出这份谱') : t('baipu:no_sgf', '这台盒子上没有这份谱')}</h4>
              {(loadError || history.error) && <p>{loadError || history.error}</p>}
            </>
          )}
        </div>
      </div>
    );
  }
  if (phase === 'loading' || history.loading) {
    return (
      <div className="kiosk-layout-b" data-testid="baipu-session-page">
        <KioskPagebar
          testId="baipu-pagebar"
          backLabel={backLabel}
          onBack={back}
          title={title}
        />
        <div className="empty" data-testid="baipu-loading"><h4>{t('baipu:loading', '正在读这份谱')}</h4></div>
      </div>
    );
  }

  // 优先级写死,互斥 —— 见页头那一行。(拍照遮罩盖在最上面,不属于这一档。)
  const mood: Mood = captureError !== null ? 'failed'
    : removalStage ? 'removal'
      : phase === 'done' ? 'done'
        : trying ? 'trying'
          : hint.open ? 'hint'
            : (camera && physical.phase === 'setup') || (!camera && manualStage === 'entry') ? 'setup'
              : 'guiding';

  const moveNo = Math.min(k + (phase === 'done' ? 0 : 1), steps.length);
  const colorWord = nextColor === 'W' ? t('baipu:white_s', '白') : t('baipu:black_s', '黑');
  const ledBad = camera ? !physical.ledOk : ledOk === false;
  const showStatusCard = collect || manual || (mood === 'guiding' && ledBad)
    || (mood !== 'guiding' && mood !== 'hint');

  // 摄像头态「把盘面摆对」说哪句 —— 收敛规则都一样,只按「为什么到这儿」换话。
  const setupCard = (): { h: string; p: string } => {
    switch (physical.reason) {
      case 'pre_remove':
        return { h: t('baipu:pre_remove_title', '先拿走落点上的旧子'), p: t('baipu:pre_remove_hint', '蓝灯处先拿走，再按谱上的颜色放回') };
      case 'capture':
        return {
          h: interpolate(t('baipu:removal_title', '请拿走被提的 {n} 子'), {
            n: setupExtra.length || (currentStep?.removed.length ?? 0),
          }),
          p: t('baipu:capture_hint_camera', '亮蓝灯的那几颗 —— 拿干净了自动下一手'),
        };
      case 'wrong':
        return {
          h: interpolate(t('baipu:wrong_title', '放错了 · 应该在 {c}'), { c: coord ?? '' }),
          p: interpolate(t('baipu:wrong_hint', '把蓝灯那颗({w})拿起来，放到 {c} —— 对上了自动继续'), {
            w: physical.wrong ? canonToGtp(physical.wrong[0], physical.wrong[1], boardSize) : '',
            c: coord ?? '',
          }),
        };
      case 'undo':
        return {
          h: interpolate(t('baipu:undo_title', '撤回到第 {n} 手'), { n: k }),
          p: t('baipu:undo_hint_camera', '蓝灯的子拿走，被提的子放回红绿灯处 —— 对上了自动继续'),
        };
      case 'restore':
        return {
          h: interpolate(t('baipu:restore_title', '把盘面摆回第 {n} 手'), { n: k }),
          p: t('baipu:restore_hint', '试下的子拿走、挪动的放回 —— 对上了自动接着摆'),
        };
      case 'verify':
        return { h: t('baipu:verify_title', '正在对一下盘面'), p: t('baipu:verify_hint', '多出来的子亮蓝灯 —— 拿走就继续') };
      default: // entry:进场先把实体盘摆成屏上这一手
        return {
          h: k === 0
            ? t('baipu:setup_clear_title', '先把盘上的子都拿下来')
            : interpolate(t('baipu:setup_entry_title', '先把盘面摆成第 {n} 手'), { n: k }),
          p: t('baipu:setup_entry_hint', '蓝灯的子拿走、红绿灯处放上 —— 对上了自动开始'),
        };
    }
  };

  // 待摆那一句:支招中 > 灯坏了 > 摄像头在看 > 手动兜底(写明为什么)> 采集机。
  const guidingLine = mood === 'hint'
    ? camera
      ? t('baipu:hint_on_hint', 'AI 支招中，识别暂停 —— 白灯是 AI 的候选点，收起支招后接着摆')
      // 手动兜底本来就没在识别,「识别暂停」是一句假话。
      : t('baipu:hint_on_hint_manual', 'AI 支招中 —— 白灯是 AI 的候选点，收起支招后接着摆')
    : ledBad
      ? interpolate(t('baipu:led_down', '灯没亮 —— 按右上角重新点灯，或照坐标 {c} 自己找'), { c: coord ?? '' })
      : camera
        ? interpolate(t('baipu:led_on_camera', '灯已点亮 —— 把{color}子放在亮着的那个交叉点，摄像头认到就自动下一手'), { color: colorWord })
        : camWhy
          ? interpolate(t('baipu:manual_hint', '{why} —— 摆好后按「确认落子」'), { why: camWhy.text })
            + (camWhy.calib ? t('baipu:manual_hint_calib', '；标定在「设置」里') : '')
          : interpolate(t('baipu:led_on', '灯已点亮 —— 把{color}子放在亮着的那个交叉点'), { color: colorWord });

  // ── 动作区:三路各一组(页头「三路」那段)──
  const confirmAction: KioskAction = mood === 'removal'
    ? {
      key: 'removed',
      // 相机图标只在真拍照时出现 —— 上线态画个相机,等于屏上说「这一下要拍照」。
      icon: collect ? 'camera' : 'hand-pointing',
      label: manualStage === 'pre' ? t('baipu:pre_remove_done', '已拿走旧子') : interpolate(t('baipu:removed_done', '已移除 {n} 子'), { n: removalPoints.length }),
      disabled: capturePending,
      onClick: handleConfirm,
    }
    : {
      key: 'confirm',
      // 手动兜底用箭头:和「试下」的手不撞(稿 17d)。
      icon: collect ? 'camera' : 'arrow-right',
      label: manualStage === 'entry' ? t('baipu:entry_confirm', '盘面已摆对') : t('baipu:confirm', '确认落子'),
      disabled: capturePending || phase === 'done' || resumePrompt !== null || (!currentStep),
      reason: phase === 'done' ? t('baipu:confirm_done_reason', '这份谱已经摆完了') : undefined,
      onClick: handleConfirm,
    };
  const undoAction: KioskAction = camera
    ? {
      key: 'undo',
      icon: 'arrow-counter-clockwise',
      label: t('baipu:undo', '撤回上一手'),
      // 立刻撤、不弹框:撤完灯带着把盘面摆回去,对上了自动继续。
      disabled: (k === 0 && physical.phase === 'await') || trying,
      reason: trying ? t('baipu:undo_try_reason', '试下中不能撤回')
        : k === 0 ? t('baipu:undo_reason', '还没摆下第一颗') : undefined,
      onClick: handleUndo,
    }
    : {
      key: 'undo',
      icon: 'arrow-counter-clockwise',
      label: t('baipu:undo', '撤回上一手'),
      disabled: k === 0 || capturePending,
      reason: k === 0 ? t('baipu:undo_reason', '还没摆下第一颗') : undefined,
      onClick: () => setUndoOpen(true),
    };
  const tryAction: KioskAction = camera
    ? {
      key: 'try',
      icon: 'hand-pointing',
      label: t('Try', '试下'),
      pressed: trying,
      disabled: phase === 'done',
      reason: phase === 'done' ? t('baipu:confirm_done_reason', '这份谱已经摆完了') : undefined,
      onClick: () => { if (!trying) hint.close(); setTrying(!trying); },
    }
    // 手动兜底:摄像头本来就没在看,「暂停识别」无从谈起 —— 灰着、说原因(暂时不可用灰着,不撤)。
    : {
      key: 'try', icon: 'hand-pointing', label: t('Try', '试下'),
      disabled: true, reason: t('baipu:try_off_reason', '摄像头没在识别'), onClick: () => {},
    };
  const hintAction: KioskAction = {
    key: 'hint',
    icon: 'lightbulb',
    label: t('Hints', 'AI支招'),
    pressed: hint.open,
    disabled: isGuest || trying || phase === 'done',
    reason: isGuest ? t('play:analysis_requires_login', '登录后可用')
      : trying ? t('baipu:hint_try_reason', '试下中摄像头不看盘，AI 不知道盘上是什么局面')
        : phase === 'done' ? t('baipu:confirm_done_reason', '这份谱已经摆完了') : undefined,
    onClick: hint.toggle,
  };
  const actions: KioskAction[] = collect
    ? [
      confirmAction,
      undoAction,
      {
        key: 'finish',
        icon: 'flag',
        label: t('baipu:finish', '完成'),
        // 采集机才有:常驻是为了格子不重排(「确认落子」一局按约 250 次,位置是肌肉记忆);
        // 摆完之前一律灰 —— 提前收工是**返回**该做的事,不是它。
        disabled: phase !== 'done' || history.saving,
        reason: phase !== 'done'
          ? interpolate(t('baipu:finish_reason', '还剩 {n} 手没摆'), { n: steps.length - k })
          : undefined,
        onClick: () => { if (history.saveError || history.error) setExitOpen(true); else back(); },
      },
    ]
    : manual
      ? [confirmAction, undoAction, tryAction, hintAction]
      : physical.stuck
        ? [
          { key: 'recheck', icon: 'arrows-clockwise', label: t('baipu:recheck', '重新识别盘面'), onClick: physical.recheck },
          { key: 'manual', icon: 'hand-pointing', label: t('baipu:switch_manual', '改用手动确认'), onClick: useManual },
          undoAction,
        ]
        : [undoAction, tryAction, hintAction];

  const cols = colsFor(boardSize);
  const boardRows = rowsFor(boardSize);

  return (
    <div className="kiosk-layout-a baipu-layout" data-testid="baipu-session-page" data-mood={mood}>
      <div className="kiosk-board" data-testid="baipu-board">
        <div className="kiosk-board__ruler kiosk-board__ruler--top">
          {cols.map((c) => <span key={`t${c}`}>{c}</span>)}
        </div>
        <div className="kiosk-board__ruler kiosk-board__ruler--left">
          {boardRows.map((r) => <span key={`l${r}`}>{r}</span>)}
        </div>
        <div className="kiosk-board__play">
          <GoBoardSvg
            size={boardSize}
            black={board.black}
            white={board.white}
            pending={pendingStone}
            atari={atari}
            remove={removeMarks}
            hint={hintMarks}
            numbers={showMoveNumbers ? board.numbers : undefined}
            label={t('baipu:board_label', '摆谱盘面：圈是下一手该落的点')}
          />
          {phase === 'done' && (
            <div className="baipu-final-result" data-testid="baipu-final-result" role="status">
              {finalResultLabel(meta?.result, meta?.ruleset, t)}
            </div>
          )}
        </div>
        <div className="kiosk-board__ruler kiosk-board__ruler--right">
          {boardRows.map((r) => <span key={`r${r}`}>{r}</span>)}
        </div>
        <div className="kiosk-board__ruler kiosk-board__ruler--bottom">
          {cols.map((c) => <span key={`b${c}`}>{c}</span>)}
        </div>
      </div>

      <div className="kiosk-rail">
        <KioskPagebar
          testId="baipu-pagebar"
          backLabel={interpolate(t("{value1}{backLabel}", "{value1}{backLabel}"), { value1: t('common:back', '返回'), backLabel: backLabel })}
          onBack={() => setExitOpen(true)}
          title={title}
          sub={interpolate(
            collect
              ? t('baipu:pagebar_sub', '第 {i} / {n} 手 · 已采集 {f} 帧')
              : t('baipu:pagebar_sub_placed', '第 {i} / {n} 手'),
            { i: Math.min(k + (phase === 'done' ? 0 : 1), steps.length), n: steps.length, f: frameCount },
          )}
          action={{
            // 2026-09-23 灯泡换成循环箭头:灯泡在对弈页是「AI 支招」,同一个图标两个意思(Fan 问过「灯泡是做什么的」)。
            icon: 'arrows-clockwise',
            label: t('baipu:relight', '重新点灯'),
            onClick: relight,
            // 这颗键兼当 LED 的状态点 —— 它本来就是这个故障的补救动作。
            state: ledBad ? 'bad' : undefined,
          }}
        />

        {!showStatusCard && !hint.open && <div className="baipu-next" role="status">
          <span className={nextColor === 'W' ? 'disc w' : 'disc b'} aria-hidden="true" />
          <strong>{coord ? interpolate(t('baipu:place_at', '当前待摆 · {c}'), { c: coord }) : t('baipu:place_none', '这一步不用摆子')}</strong>
          <span>{t('baipu:auto_recognize', '识别后自动继续')}</span>
        </div>}
        {/* 异常、试下和采集态保留完整的当前操作说明。 */}
        {showStatusCard && <div className={`pcard ${PCARD_CLASS[mood]}`.trim()} data-testid="baipu-pcard" data-mood={mood}>
          {nextColor && (mood === 'guiding' || mood === 'hint' || mood === 'setup' || mood === 'trying')
            && <span className={nextColor === 'B' ? 'disc b' : 'disc w'} />}
          <div>
            {mood === 'failed' ? (
              <>
                <h4>{t('baipu:failed_title', '这一手没采上')}</h4>
                {/* 服务端原文塞 title,不上屏:`.pcard p` 是 11px 单行省略,印上去只会被截断,
                    而站在盘前的人也不 debug HTTP。
                    ⚠️ **几何那一种不能说「再按一次」** —— 它的 409 会一直是同一个,
                    人照着做只会一直按下去。那一种要说的是「去哪儿修」。 */}
                <p title={captureError || undefined}>
                  {captureReason === 'geometry'
                    ? t('baipu:failed_hint_geometry', '棋盘位置对不上了 —— 去设置里重新标定，再按一次没用')
                    : t('baipu:failed_hint', '子先别动 —— 再按一次「确认落子」')}
                </p>
              </>
            ) : mood === 'removal' ? (
              <>
                <h4>{manualStage === 'pre' ? t('baipu:pre_remove_title', '先拿走落点上的旧子') : interpolate(t('baipu:removal_title', '请拿走被提的 {n} 子'), { n: removalPoints.length })}</h4>
                <p>{manualStage === 'pre' ? t('baipu:pre_remove_hint', '蓝灯处先拿走，再按谱上的颜色放回') : t('baipu:removal_hint', '亮蓝灯的那几颗 —— 提子要人自己拿，拿完再按「已移除」')}</p>
              </>
            ) : mood === 'done' ? (
              <>
                <h4>{t('baipu:done_title', '这份谱摆完了')}</h4>
                <p>{collect
                  ? interpolate(t('baipu:done_hint', '一共 {n} 手 · 采到 {f} 帧'), { n: steps.length, f: frameCount })
                  : interpolate(t('baipu:done_hint_saved', '一共 {n} 手 · 按左上角返回'), { n: steps.length })}</p>
              </>
            ) : mood === 'trying' ? (
              <>
                <h4>{t('baipu:trying_title', '试下中 · 摄像头暂停识别')}</h4>
                <p>{t('baipu:trying_hint', '盘上随便摆、推演。再按「试下」回到谱上，灯会带你把盘面摆回去')}</p>
              </>
            ) : mood === 'setup' ? (
              <>
                <h4>{!camera ? interpolate(t('baipu:setup_entry_title', '先把盘面摆成第 {n} 手'), { n: k }) : setupCard().h}</h4>
                <p>{!camera ? t('baipu:manual_entry_hint', '照屏上的盘面摆好，再按「盘面已摆对」') : setupCard().p}</p>
              </>
            ) : (
              <>
                <h4>{manual
                  ? t('baipu:led_value_manual', '手动确认')
                  : ledBad ? t('baipu:led_problem', '指示灯未亮')
                    : coord
                      ? interpolate(t('baipu:place_at', '当前待摆 · {c}'), { c: coord })
                      : t('baipu:place_none', '这一步不用摆子')}</h4>
                <p>{guidingLine}</p>
              </>
            )}
          </div>
          <div className="clock">
            <b>{mood === 'removal' ? removalPoints.length : moveNo}</b>
            <span>{mood === 'removal' ? t('baipu:stones_unit', '子') : t('baipu:which_move', '第几手')}</span>
          </div>
        </div>}

        <div className="baipu-players ai-player-cards kiosk-player-pair" role="group" aria-label={t('game:players', '对局双方')}>{!collect && ([
          {
            color: 'B' as const,
            name:
              kifuAlbumId !== null
                ? ((!resolvedKifuMeta?.lang || resolvedKifuMeta.lang === lang)
                    ? resolvedKifuMeta?.display_player_black?.trim()
                    : null) ||
                  resolvedKifuMeta?.player_black?.trim() ||
                  meta?.player_black?.trim() ||
                  t('game:black_side', '黑方')
                : meta?.player_black?.trim() || t('game:black_side', '黑方'),
            side: t('game:plays_black', '执黑'),
            kifuRank:
              kifuAlbumId !== null
                ? formatKifuRank(resolvedKifuMeta?.display_black_rank, resolvedKifuMeta?.black_rank || meta?.player_black_rank, t, lang)
                : null,
            legacyRank: kifuAlbumId === null ? presentPlayerRank(knownRank(meta?.player_black_rank), t) : null,
          },
          {
            color: 'W' as const,
            name:
              kifuAlbumId !== null
                ? ((!resolvedKifuMeta?.lang || resolvedKifuMeta.lang === lang)
                    ? resolvedKifuMeta?.display_player_white?.trim()
                    : null) ||
                  resolvedKifuMeta?.player_white?.trim() ||
                  meta?.player_white?.trim() ||
                  t('game:white_side', '白方')
                : meta?.player_white?.trim() || t('game:white_side', '白方'),
            side: t('game:plays_white', '执白'),
            kifuRank:
              kifuAlbumId !== null
                ? formatKifuRank(resolvedKifuMeta?.display_white_rank, resolvedKifuMeta?.white_rank || meta?.player_white_rank, t, lang)
                : null,
            legacyRank: kifuAlbumId === null ? presentPlayerRank(knownRank(meta?.player_white_rank), t) : null,
          },
        ]).map(({ color, name, side, kifuRank, legacyRank }, index) => {
          const turn = nextColor === color && phase !== 'done' && mood !== 'trying' && mood !== 'hint';
          return (
            <div key={color} className={`pcard ai-player-card kiosk-player-card${turn ? ' turn' : ''}`} data-testid={`baipu-player-${color === 'B' ? 'black' : 'white'}`} data-turn={turn}>
              <PlayerCardSurface left={index === 0} />
              <span className={color === 'B' ? 'disc b' : 'disc w'} aria-hidden="true" />
              <div>
                <h4 className="kiosk-player-name-line">
                  <span title={name}>{name}</span>
                  {legacyRank ? (
                    <span className="kiosk-player-rank" title={legacyRank.title}>{legacyRank.label}</span>
                  ) : kifuRank ? (
                    <span className="kiosk-player-rank" title={kifuRank}>{kifuRank}</span>
                  ) : null}
                </h4>
                <p>{side}{turn && coord ? ` · ${coord}` : ''}</p>
              </div>
            </div>
          );
        })}</div>

        {/* ── AI 支招只在打开时出现；采集机保留帧数和几何状态。 */}
        {hint.open ? (
          <KioskFold
            fold="hint"
            testId="baipu-hint-fold"
            title={camera ? t('baipu:hint_paused_title', 'AI支招 · 识别暂停') : t('baipu:hint_title', 'AI 支招 · 白灯闪烁处')}
            value={t('baipu:hint_resume', '再按AI支招继续摆谱')}
            bodyClassName="ledger"
          >
            {hint.status === 'loading' ? (
              <div className="lrow"><b>{t('baipu:hint_loading', 'AI 正在算这一手…')}</b></div>
            ) : hint.status === 'error' || hint.rows.length === 0 ? (
              <div className="lrow"><b className="warn">{t('baipu:hint_failed', '没算出来 —— 收起后再按一次试试')}</b></div>
            ) : hint.rows.map((r, i) => (
              <div className="lrow" key={r.move}>
                <b>{`${i + 1} · ${r.move}`}</b>
                <i>{interpolate(t('baipu:hint_row', '胜率 {w}% · 目差 {s}'), { w: (r.winrate * 100).toFixed(1), s: signed(r.scoreLead) })}</i>
              </div>
            ))}
          </KioskFold>
        ) : collect ? (
          <KioskFold
            fold="cam"
            testId="baipu-cam-fold"
            title={t('baipu:cam_title', '摄像头 · 这一手要采一帧')}
            // 收起的是明细不是结论:没接采集 / 几何有话说,这两句收起来也得看得见。
            value={captureDisabled
              ? t('baipu:capture_off', '这台机器没接采集')
              : driftWord ?? t('baipu:hands_off', '手不要在盘上')}
            bodyClassName="ledger"
          >
            <div className="lrow">
              <b>{interpolate(t('baipu:frames_n', '已采集 {n} 帧'), { n: frameCount })}</b>
              <span className="led" style={{ background: LED_HEX.black }} aria-hidden="true" />
              <i>{t('baipu:legend_black', '红灯 = 放黑子')}</i>
            </div>
            <div className="lrow">
              <b>{latestSavedFile
                ? interpolate(t('baipu:latest_saved', '最近保存 {f}'), { f: latestSavedFile })
                : t('baipu:no_frame_yet', '还没存过帧')}</b>
              <span className="led" style={{ background: LED_HEX.white }} aria-hidden="true" />
              <i>{t('baipu:legend_white', '绿灯 = 放白子')}</i>
            </div>
            <div className="lrow">
              <b>{interpolate(
                t('baipu:removed_n', '本手提子 {n} 子'),
                { n: mood === 'removal' ? removalPoints.length : 0 },
              )}</b>
              <span className="led" style={{ background: LED_HEX.remove }} aria-hidden="true" />
              <i>{t('baipu:legend_remove', '蓝灯 = 该拿走')}</i>
            </div>
            {driftText && (
              <div className="lrow" data-testid="baipu-drift-row" data-drift-status={drifted?.key}>
                <b style={drifted?.bad ? { color: 'var(--warn)' } : undefined}>{driftText}</b>
              </div>
            )}
          </KioskFold>
        ) : null}

        {(history.record || history.error || history.saveError || history.saving) && <div className="pcard" data-testid="baipu-history-status" role="status">
          <div><p>{history.saving ? t('kifu:history_saving', '正在保存进度')
            : history.saveError ? t('kifu:history_save_error', '进度保存失败')
              : history.error ? t('kifu:history_error', '摆谱历史暂不可用')
                : history.record?.sync_state === 'conflict' ? t('kifu:history_conflict', '进度冲突，请选择保留哪份')
                  : history.record?.sync_state === 'pending' ? t('kifu:history_pending', '已保存到本机，等待同步')
                    : history.record?.sync_state === 'refused' ? t('kifu:history_refused', '本机已保存，同步被拒绝')
                      : history.record?.authority === 'local_cache' ? t('kifu:history_local_cache', '账户的本机缓存')
                        : history.record?.authority === 'this_node' ? t('kifu:history_this_node', '保存在此设备') : t('kifu:history_saved', '进度已保存')}</p>
            {history.saveError && <Button disabled={history.saving} onClick={() => void history.save(cursorRef.current)}>{t('common:retry', '重试')}</Button>}
            {history.record?.sync_state === 'conflict' && <div>
              <Button disabled={history.saving} onClick={() => void resolveHistory('use_cloud')}>{t('kifu:history_use_cloud', '使用云端进度')}</Button>
              <Button disabled={history.saving} onClick={() => void resolveHistory('keep_local')}>{t('kifu:history_keep_local', '保留本机进度')}</Button>
            </div>}
          </div>
        </div>}

        <div className="baipu-tabs-bar">
          <div className="baipu-tabs" role="tablist" aria-label={t('baipu:panel_tabs', '摆谱信息')}>
            <button type="button" role="tab" id="baipu-tab-moves" aria-controls="baipu-panel-moves" aria-selected={railTab === 'moves'} onClick={() => setRailTab('moves')}>{t('baipu:moves_tab', '着法')}</button>
            <button type="button" role="tab" id="baipu-tab-info" aria-controls="baipu-panel-info" aria-selected={railTab === 'info'} onClick={() => setRailTab('info')}>{t('baipu:info_tab', '棋谱')}</button>
          </div>
          <button
            type="button"
            className="baipu-numbers-toggle"
            aria-pressed={showMoveNumbers}
            onClick={() => setShowMoveNumbers((v) => !v)}
          >
            <Icon name="list-numbers" />
            {t('report:move_numbers', '手数')}
          </button>
        </div>
        <div id="baipu-panel-moves" role="tabpanel" aria-labelledby="baipu-tab-moves" className="baipu-tab-panel" hidden={railTab !== 'moves'}>
        {/* ── 已经摆过的 ── */}
        <KioskFold
          fold="moves"
          grow
          testId="baipu-moves-fold"
          title={t('baipu:moves_title', '已经摆过的')}
          value={interpolate(t('baipu:moves_value', '{k} 手 / 共 {n}'), { k, n: steps.length })}
          bodyClassName="mvrows"
        >
          {rows.length === 0 ? (
            <span className="n">{t('baipu:no_moves', '这份谱里没有着法')}</span>
          ) : rows.map((r) => (
            <BaipuMoveRow key={r.n} row={r} k={k} nowRef={nowRef} passLabel={t('baipu:pass', '虚手')} />
          ))}
        </KioskFold>
        </div>
        <section id="baipu-panel-info" role="tabpanel" aria-labelledby="baipu-tab-info" className="baipu-tab-panel baipu-info" hidden={railTab !== 'info'}>
          <h3>{title}</h3>
          <p>{boardSize} {t('game:board_size_unit', '路')} · {t('game:komi', '贴目')} {meta?.komi ?? '—'}</p>
          <p>{guidingLine}</p>
        </section>

        <KioskActions
          testId="baipu-actions"
          ariaLabel={t('baipu:actions', '摆谱操作')}
          actions={actions}
        />
      </div>

      {capturePending && (
        <Dialog className="baipu-dialog" open disableEscapeKeyDown data-testid="baipu-capture-pending">
          <DialogTitle>{t('baipu:capturing', '正在拍照，请勿伸手')}</DialogTitle>
          <DialogContent><Typography>{t('baipu:capturing_hint', '手挡住了这一手就采不到，得重来。')}</Typography></DialogContent>
        </Dialog>
      )}

      {resumePrompt !== null && (
        <Dialog className="baipu-dialog" open data-testid="baipu-resume">
          <DialogTitle>{t('baipu:resume_ask', '接着上次摆？')}</DialogTitle>
          <DialogContent><Typography>{interpolate(
              collect
                ? t('baipu:resume_body', '上次摆到第 {n} 手。重新开始会覆盖已经采过的帧。')
                : t('baipu:resume_body_placed', '上次摆到第 {n} 手。从头摆要先把盘上的子都拿下来。'),
              { n: resumePrompt },
            )}</Typography></DialogContent>
          <DialogActions sx={{ gap: 1 }}>
              <Button variant="outlined" data-testid="baipu-resume-restart"
                onClick={() => {
                  void history.save(0);
                  setOverwriteExisting(true);
                  setFrameCount(0); setLatestSavedFile(null); setCaptureError(null); setDrift(null);
                  initialCapturedRef.current = false;
                  commitCursor(0, false); setManualAction({ k: 0, stage: 'entry' }); setResumePrompt(null); setReconcileRevision(v => v + 1);
                }}
              >{t('baipu:restart', '从头摆')}</Button>
              <Button variant="contained" data-testid="baipu-resume-continue"
                onClick={() => { commitCursor(resumePrompt, false); setManualAction({ k: resumePrompt, stage: 'entry' }); setOverwriteExisting(false); setResumePrompt(null); setReconcileRevision(v => v + 1); }}
              >{t('baipu:resume', '接着摆')}</Button>
          </DialogActions>
        </Dialog>
      )}

      {undoOpen && (
        <Dialog className="baipu-dialog" open onClose={() => setUndoOpen(false)} data-testid="baipu-undo-confirm">
          <DialogTitle>{t('baipu:undo_ask', '撤回上一手？')}</DialogTitle>
          <DialogContent><Typography>{t('baipu:undo_body', '先把刚摆的那颗子从盘上拿下来（被提的子也放回去），再按「已撤回」。')}</Typography></DialogContent>
          <DialogActions sx={{ gap: 1 }}>
              <Button variant="outlined" onClick={() => setUndoOpen(false)}>{t('cancel', '取消')}</Button>
              <Button variant="contained" data-testid="baipu-undo-confirm-action" onClick={handleUndo}>
                {t('baipu:undo_done', '已撤回')}
              </Button>
          </DialogActions>
        </Dialog>
      )}

      {/* 退出确认。**不是实现遗留,是这一屏已采纳的裁定**:「确认落子」一局按约 250 次,
          退出按一次,两颗不能同排;解法是移到角上(页控条)+ 二次确认,两半配套。 */}
      {exitOpen && (
        <Dialog className="baipu-dialog" open onClose={() => setExitOpen(false)} data-testid="baipu-exit-confirm">
          <DialogTitle>{t('baipu:exit_ask', '退出摆谱？')}</DialogTitle>
          <DialogContent><Typography>{history.saving ? t('kifu:history_saving', '正在保存进度')
            : history.saveError ? t('kifu:history_save_error', '进度未保存，请重试')
              : history.error ? t('kifu:history_error', '摆谱记录暂时不可用')
                : t('baipu:exit_body_neutral', '退出后，可从棋谱页重新打开这份谱。')}</Typography></DialogContent>
          <DialogActions sx={{ gap: 1 }}>
              <Button variant="outlined" onClick={() => setExitOpen(false)}>{t('cancel', '取消')}</Button>
              <Button
                variant="contained" color="error" data-testid="baipu-exit-confirm-action"
                disabled={history.saving}
                onClick={back}
              >{history.saveError || history.error ? t('baipu:exit_anyway', '仍然退出') : t('baipu:exit', '退出')}</Button>
          </DialogActions>
        </Dialog>
      )}
    </div>
  );
};

type BaipuMoveRowData = { n: number; b: string | null; w: string | null; bAt: number; wAt: number };

export interface BaipuMoveRowProps {
  row: BaipuMoveRowData;
  k: number;
  nowRef: React.MutableRefObject<HTMLSpanElement | null>;
  passLabel: string;
}

const cellStatus = (at: number, k: number): number => {
  if (at < 0) return 0; // empty
  if (at === k - 1) return 3; // now
  return at < k ? 2 : 1; // 2 = done, 1 = future
};

// eslint-disable-next-line react-refresh/only-export-components
export function areBaipuMoveRowPropsEqual(prev: BaipuMoveRowProps, next: BaipuMoveRowProps): boolean {
  if (prev.row !== next.row || prev.passLabel !== next.passLabel || prev.nowRef !== next.nowRef) return false;
  return (
    cellStatus(prev.row.bAt, prev.k) === cellStatus(next.row.bAt, next.k)
    && cellStatus(prev.row.wAt, prev.k) === cellStatus(next.row.wAt, next.k)
  );
}

/** 着法表一行:回合号 + 黑 + 白。当前那一手高亮,并把 ref 交出去好滚到视野里。 */
export const BaipuMoveRow = memo(function BaipuMoveRow({ row, k, nowRef, passLabel }: BaipuMoveRowProps) {
  const cell = (label: string | null, at: number) => {
    if (at < 0) return <span className="mv" />;
    // 「已经摆过的」= 下标 < k。当前那一手(下标 k)还没摆,不算。
    const done = at < k;
    const isNow = at === k - 1;
    return (
      <span ref={isNow ? nowRef : undefined} className={isNow ? 'mv now' : 'mv'} style={done ? undefined : { opacity: 0.35 }}>
        {label ?? passLabel}
      </span>
    );
  };
  return (
    <>
      <span className="n">{row.n}</span>
      {cell(row.b, row.bAt)}
      {cell(row.w, row.wAt)}
    </>
  );
}, areBaipuMoveRowPropsEqual);

export default BaipuSessionPage;
