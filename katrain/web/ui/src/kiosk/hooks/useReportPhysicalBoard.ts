import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { BaipuAPI, canonToGtp, type BaipuStep } from '../../api/baipuApi';
import { REPORT_HINT_LED_COLORS } from '../../api/ledApi';
import type { RankedCandidatePoint } from '../../features/analysis/kioskCandidates';
import { useTranslation } from '../../hooks/useTranslation';
import { replayBaipuMatrix } from '../../utils/baipuReplay';
import { useOptionalGeometry } from '../context/GeometryContext';
import { useOptionalVision } from '../context/VisionContext';
import { interpolate } from '../utils/interpolate';
import { usePhysicalBaipu, type LedPoint, type NextStone } from './usePhysicalBaipu';
import { useVisionSync } from './useVisionSync';

const EMPTY_BOARD: number[][] = [];

export function playedMovesBefore(steps: readonly BaipuStep[], stepIndex: number): number {
  let count = 0;
  const limit = Math.min(stepIndex, steps.length);
  for (let i = 0; i < limit; i += 1) {
    const kind = steps[i].kind;
    if (kind === 'move' || kind === 'pass') count += 1;
  }
  return count;
}

export function stepIndexForMove(steps: readonly BaipuStep[], moveNumber: number): number {
  const target = Math.max(0, moveNumber) + 1;
  let seen = 0;
  for (let i = 0; i < steps.length; i += 1) {
    const kind = steps[i].kind;
    if (kind === 'move' || kind === 'pass') {
      seen += 1;
      if (seen === target) return i;
    }
  }
  return steps.length;
}

export interface PhysicalNotice {
  kind: 'loading' | 'error' | 'connecting' | 'setup' | 'wrong' | 'capture';
  message: string;
  canRelight?: boolean;
}

export interface UseReportPhysicalBoardOptions {
  identity: string;
  sgf: string | null | undefined;
  boardSize: number;
  currentMove: number;
  onMoveChange: (move: number) => void;
  onMatchedSound?: (nextMove: number) => void;
  showAiMarkers: boolean;
  tryMoveMode: boolean;
  activeMove: string | null;
  rankedCandidates: readonly RankedCandidatePoint[];
  onEnterPhysical: () => void;
}

export interface UseReportPhysicalBoardResult {
  enabled: boolean;
  disabled: boolean;
  disabledReason: string | undefined;
  needsCalibration: boolean;
  statusLabel: string | null;
  notice: PhysicalNotice | null;
  toggle: () => void;
  disable: () => void;
  relight: () => void;
}

interface PhysicalState {
  identity: string;
  enabled: boolean;
  steps: BaipuStep[] | null;
  loading: boolean;
  loadError: string | null;
  stepIndex: number;
  reconcileRevision: number;
}

const initialPhysicalState = (identity: string): PhysicalState => ({
  identity,
  enabled: false,
  steps: null,
  loading: false,
  loadError: null,
  stepIndex: 0,
  reconcileRevision: 0,
});

export function useReportPhysicalBoard(options: UseReportPhysicalBoardOptions): UseReportPhysicalBoardResult {
  const {
    identity,
    sgf,
    boardSize,
    currentMove,
    onMoveChange,
    onMatchedSound,
    showAiMarkers,
    tryMoveMode,
    activeMove,
    rankedCandidates,
    onEnterPhysical,
  } = options;

  const { t } = useTranslation();

  const vision = useOptionalVision();
  const geometry = useOptionalGeometry();
  const visionEnabled = !!vision?.visionStatus?.enabled;
  const geoStatus = geometry?.status;
  const geometryConfirmed = !geoStatus || geoStatus.phase === 'disabled'
    || (geoStatus.phase === 'ready' && geoStatus.session_calibrated && geoStatus.capabilities.geometry_ready);
  const cameraReady = visionEnabled && !!vision?.visionStatus?.recognitionReady && geometryConfirmed;

  const disabled = !sgf || boardSize !== 19 || (vision != null && !visionEnabled);
  const disabledReason = !sgf
    ? t('kifu:need_sgf', '这一局还没读到谱')
    : boardSize !== 19
      ? interpolate(t('kifu:wrong_size_reason', '这是 {n} 路的谱 —— 实体盘只摆得了 19 路'), { n: boardSize })
      : (vision != null && !visionEnabled)
        ? t('baipu:cam_none', '没接摄像头')
        : undefined;

  const [rawState, setRawState] = useState<PhysicalState>(() => initialPhysicalState(identity));
  if (rawState.identity !== identity) {
    setRawState(initialPhysicalState(identity));
  }
  const state = rawState.identity === identity ? rawState : initialPhysicalState(identity);

  const tRef = useRef(t);
  const currentMoveRef = useRef(currentMove);
  const stepsRef = useRef(state.steps);
  const stepIndexRef = useRef(state.stepIndex);
  const onMoveChangeRef = useRef(onMoveChange);
  const onMatchedSoundRef = useRef(onMatchedSound);
  const lastSyncedMoveRef = useRef(currentMove);

  useLayoutEffect(() => {
    tRef.current = t;
    currentMoveRef.current = currentMove;
    stepsRef.current = state.steps;
    stepIndexRef.current = state.stepIndex;
    onMoveChangeRef.current = onMoveChange;
    onMatchedSoundRef.current = onMatchedSound;
  });

  useLayoutEffect(() => {
    lastSyncedMoveRef.current = currentMoveRef.current;
  }, [identity]);

  const updateState = useCallback(
    (updater: (prev: PhysicalState) => PhysicalState) => {
      setRawState((prev) => {
        const base = prev.identity === identity ? prev : initialPhysicalState(identity);
        return updater(base);
      });
    },
    [identity],
  );

  const disable = useCallback(() => {
    updateState((prev) => ({ ...prev, enabled: false }));
  }, [updateState]);

  const toggle = useCallback(() => {
    if (state.enabled) {
      updateState((prev) => ({ ...prev, enabled: false }));
      return;
    }
    if (disabled) return;
    onEnterPhysical();
    const idx = state.steps ? stepIndexForMove(state.steps, 0) : 0;
    lastSyncedMoveRef.current = 0;
    stepIndexRef.current = idx;
    updateState((prev) => ({
      ...prev,
      enabled: true,
      loading: prev.steps === null,
      loadError: null,
      stepIndex: idx,
    }));
  }, [state.enabled, state.steps, disabled, onEnterPhysical, updateState]);

  // Lazy-load authoritative placement steps only when physical board is enabled.
  useEffect(() => {
    if (!state.enabled || !sgf || state.steps !== null) return;
    let cancelled = false;
    // eslint-disable-next-line react-hooks/set-state-in-effect -- mark async BaipuAPI.load pending immediately
    setRawState((prev) => {
      const base = prev.identity === identity ? prev : initialPhysicalState(identity);
      return { ...base, loading: true, loadError: null };
    });
    BaipuAPI.load({ sgf })
      .then((resp) => {
        if (cancelled) return;
        if (resp.board_size !== 19) {
          const message = interpolate(
            tRef.current('kifu:wrong_size_reason', '这是 {n} 路的谱 —— 实体盘只摆得了 19 路'),
            { n: resp.board_size },
          );
          setRawState((prev) => (prev.identity === identity ? { ...prev, loading: false, loadError: message } : prev));
          return;
        }
        const idx = stepIndexForMove(resp.steps, currentMoveRef.current);
        lastSyncedMoveRef.current = currentMoveRef.current;
        stepIndexRef.current = idx;
        setRawState((prev) => (
          prev.identity === identity ? { ...prev, loading: false, steps: resp.steps, stepIndex: idx } : prev
        ));
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        const message = err instanceof Error && err.message ? err.message : 'load_failed';
        setRawState((prev) => (prev.identity === identity ? { ...prev, loading: false, loadError: message } : prev));
      });
    return () => {
      cancelled = true;
      setRawState((prev) => (prev.identity === identity ? { ...prev, loading: false } : prev));
    };
  }, [state.enabled, identity, sgf, state.steps]);

  // Sync manual cursor jumps while physical board is active.
  useEffect(() => {
    if (!state.enabled || !state.steps) return;
    if (lastSyncedMoveRef.current === currentMove) return;
    lastSyncedMoveRef.current = currentMove;
    const idx = stepIndexForMove(state.steps, currentMove);
    stepIndexRef.current = idx;
    updateState((prev) => ({
      ...prev,
      stepIndex: idx,
      reconcileRevision: prev.reconcileRevision + 1,
    }));
  }, [state.enabled, state.steps, currentMove, updateState]);

  const onMatched = useCallback(() => {
    const s = stepsRef.current;
    const idx = stepIndexRef.current;
    if (!s || idx >= s.length) return;
    const matchedStep = s[idx];
    const prevMove = playedMovesBefore(s, idx);
    const nextIdx = idx + 1;
    const nextMove = playedMovesBefore(s, nextIdx);
    lastSyncedMoveRef.current = nextMove;
    stepIndexRef.current = nextIdx;
    updateState((prev) => ({ ...prev, stepIndex: nextIdx }));
    if (matchedStep?.kind === 'move' && nextMove > prevMove) {
      onMatchedSoundRef.current?.(nextMove);
    }
    onMoveChangeRef.current(nextMove);
  }, [updateState]);

  const isDone = !!state.steps && state.stepIndex >= state.steps.length;
  const showPhysicalHints = state.enabled && showAiMarkers && !tryMoveMode && !activeMove;
  const paused = showAiMarkers || tryMoveMode || !!activeMove || isDone;

  const hintLeds: LedPoint[] = useMemo(
    () => (showPhysicalHints
      ? rankedCandidates.slice(0, REPORT_HINT_LED_COLORS.length).map((c, idx) => ({
        row: c.vision_rc[0],
        col: c.vision_rc[1],
        color: REPORT_HINT_LED_COLORS[idx],
      }))
      : []),
    [showPhysicalHints, rankedCandidates],
  );

  const currentStep = state.steps && state.stepIndex < state.steps.length
    ? state.steps[state.stepIndex]
    : undefined;
  const isPlaceable = !!currentStep
    && (currentStep.requires_placement ?? (currentStep.kind !== 'pass' && currentStep.kind !== 'clear'));
  const nextStone: NextStone | null = useMemo(() => {
    if (!isPlaceable || !currentStep || currentStep.row == null || currentStep.col == null || !currentStep.color) {
      return null;
    }
    return { row: currentStep.row, col: currentStep.col, color: currentStep.color === 'B' ? 1 : 2 };
  }, [isPlaceable, currentStep]);

  const board = useMemo(
    () => (state.steps ? replayBaipuMatrix(state.steps, state.stepIndex, boardSize) : EMPTY_BOARD),
    [state.steps, state.stepIndex, boardSize],
  );

  const visionSync = useVisionSync(null, undefined, undefined, state.enabled && cameraReady, { publishEvents: 'none' });
  const nextStep = state.steps && state.stepIndex + 1 < state.steps.length
    ? state.steps[state.stepIndex + 1]
    : undefined;
  const physical = usePhysicalBaipu({
    enabled: state.enabled && cameraReady && !!state.steps,
    visionConnected: visionSync.connected,
    syncEvents: visionSync.syncEvents,
    subscribeVisionEvents: visionSync.subscribe,
    identity: `${identity}:physical`,
    revision: state.reconcileRevision,
    k: state.stepIndex,
    step: currentStep,
    nextStep,
    board,
    next: nextStone,
    paused,
    hintLeds,
    hintBlink: false,
    onMatched,
  });

  const needsCalibration = state.enabled && visionEnabled && !geometryConfirmed;
  const connecting = visionEnabled && (!cameraReady || !visionSync.connected);

  const statusLabel: string | null = !state.enabled
    ? null
    : state.loadError
      ? t('report:physical_load_failed', '实体盘 · 加载失败')
      : state.loading
        ? t('report:physical_loading', '实体盘 · 准备中')
        : connecting
          ? t('report:physical_connecting', '实体盘 · 连接中')
          : isDone
            ? t('report:physical_done', '实体盘 · 已摆完')
            : showPhysicalHints
              ? t('report:physical_hint', '实体盘 · 支招（亮候选灯）')
              : tryMoveMode || activeMove
                ? t('report:physical_paused', '实体盘 · 暂停识子')
                : nextStone
                  ? interpolate(t('report:physical_next', '实体盘 · 待摆 {color} {coord}'), {
                    color: nextStone.color === 1 ? t('review:black', '黑') : t('review:white', '白'),
                    coord: canonToGtp(nextStone.row, nextStone.col, boardSize),
                  })
                  : t('report:physical_recognizing', '实体盘 · 识别中');

  const notice: PhysicalNotice | null = (() => {
    if (!state.enabled) return null;
    if (state.loadError) return { kind: 'error', message: state.loadError };
    if (state.loading) return { kind: 'loading', message: t('baipu:loading', '正在读这份谱') };
    if (connecting) return { kind: 'connecting', message: t('baipu:cam_connecting', '正在连接摄像头') };
    if (!cameraReady || (physical.phase !== 'setup' && physical.phase !== 'await')) return null;

    const hasMismatch = physical.wrong !== null || physical.missing.length > 0 || physical.extra.length > 0;
    if (!hasMismatch && !physical.stuck) return null;

    const canRelight = physical.stuck ? true : undefined;
    if (physical.wrong !== null || (physical.phase === 'setup' && physical.reason === 'wrong')) {
      const message = physical.wrong && nextStone
        ? interpolate(t('baipu:wrong_hint', '把蓝灯那颗({w})拿起来，放到 {c} —— 对上了自动继续'), {
          w: canonToGtp(physical.wrong[0], physical.wrong[1], boardSize),
          c: canonToGtp(nextStone.row, nextStone.col, boardSize),
        })
        : t('baipu:wrong_move', '落子位置不对，请按亮灯处调整');
      return { kind: 'wrong', message, canRelight };
    }
    if (physical.phase === 'setup' && (physical.reason === 'capture' || physical.reason === 'pre_remove')) {
      const message = physical.reason === 'pre_remove'
        ? t('baipu:pre_remove_title', '先拿走落点上的旧子')
        : interpolate(t('baipu:removal_title', '请拿走被提的 {n} 子'), {
          n: physical.extra.length || (currentStep?.removed.length ?? 0),
        });
      return { kind: 'capture', message, canRelight };
    }
    if (physical.phase === 'await' && physical.stuck) {
      const message = nextStone
        ? interpolate(t('report:physical_await_stuck', '等待落子 {coord}，如灯未亮可重亮灯'), {
          coord: canonToGtp(nextStone.row, nextStone.col, boardSize),
        })
        : t('report:physical_stuck_hint', '长时间未识别到变化，可点重亮灯');
      return { kind: 'setup', message, canRelight: true };
    }
    const message = physical.extra.length > 0 && physical.missing.length > 0
      ? t('baipu:setup_entry_hint', '蓝灯的子拿走、红绿灯处放上 —— 对上了自动开始')
      : physical.extra.length > 0
        ? t('baipu:verify_hint', '多出来的子亮蓝灯 —— 拿走就继续')
        : physical.missing.length > 0
          ? t('baipu:setup_missing_hint', '请在亮灯交叉点放上对应棋子')
          : t('report:physical_stuck_hint', '长时间未识别到变化，可点重亮灯');
    return { kind: 'setup', message, canRelight };
  })();

  const relight = useCallback(() => {
    physical.relight();
  }, [physical]);

  return {
    enabled: state.enabled,
    disabled,
    disabledReason,
    needsCalibration,
    statusLabel,
    notice,
    toggle,
    disable,
    relight,
  };
}
