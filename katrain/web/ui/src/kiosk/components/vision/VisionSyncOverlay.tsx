import { useState, useEffect, useRef, useCallback } from 'react';
import {
  Snackbar,
  Alert,
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  Typography,
} from '@mui/material';
import { Warning as WarningIcon, CheckCircle as CheckIcon } from '@mui/icons-material';
import CaptureGuide from './CaptureGuide';
import BoardMismatchDialog, { rcToXy } from '../physical/BoardMismatchDialog';
import AmbiguousMoveCard from '../physical/AmbiguousMoveCard';
import MoveConflictDialog from '../physical/MoveConflictDialog';
import { API, type GameState, type VisionRecoveryIdentity, type RecoveryRefreshResult } from '../../../api';
import { useTranslation } from '../../../hooks/useTranslation';
import type { VisionSyncEvent, SyncEventType } from '../../hooks/useVisionSync';
import { useVoice, type VoiceName } from '../../hooks/useVoice';
import {
  initialRecoveryState,
  reduceRecoveryState,
  type PendingStone,
  type RecoveryState,
} from './visionRecovery';

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

interface VisionSyncOverlayProps {
  syncEvents: VisionSyncEvent[];
  onDismiss?: () => void;
  onExit?: () => void;
  exitConfirmationOpen?: boolean;
  sessionId: string | null;
  gameId?: string | null;
  onRefreshState?: (verified: VisionRecoveryIdentity) => Promise<RecoveryRefreshResult>;
  onStateUpdate?: (state: GameState) => void;
  boardSize: number;
  playerToMove: string | null;
  currentNodeId: number | null;
  /** Human stone already sent to a remote platform; its local game record has
   * not advanced yet, so the same-cell camera diff is expected until the reply. */
  platformPendingStone?: PendingStone | null;
  /** Board-loss precedence (Task B1.4, wired from GamePage.tsx): true while a
   * higher-priority board-loss surface (the escalation dialog or the recalibration
   * modal) is already up, so this generic "board detection abnormal" dialog never
   * stacks on top of / behind it. Default false — unrelated call sites are unaffected. */
  suppressBoardLost?: boolean;
  onAttentionChange?: (points: Array<{ row: number; col: number }>) => void;
}

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const SNACKBAR_DURATION = 5000;
const BOARD_LOST_THRESHOLD_MS = 10_000;
const RESOLVED_MISMATCH_GRACE_MS = 4_000;

type ToastSeverity = 'warning' | 'success' | 'info' | 'error';

interface ToastConfig {
  message: string;
  severity: ToastSeverity;
  icon?: React.ReactNode;
}

const TOAST_MAP: Partial<Record<SyncEventType, ToastConfig>> = {
  degraded: {
    message: '检测质量下降，请检查光线',
    severity: 'warning',
    icon: <WarningIcon />,
  },
  board_reacquired: {
    message: '棋盘已重新检测到',
    severity: 'success',
    icon: <CheckIcon />,
  },
};

function colorToLetter(color: number | null | undefined, playerToMove: string | null): 'B' | 'W' | undefined {
  if (color === 1) return 'B';
  if (color === 2) return 'W';
  if (playerToMove === 'B' || playerToMove === 'W') return playerToMove;
  return undefined;
}

function buildReviewScopeKey(
  bindingKey: string,
  currentNodeId: number | null,
  blocking: RecoveryState['blocking'],
): string {
  const blockingKey = blocking?.kind === 'conflict'
    ? `conflict:${blocking.conflictId}`
    : blocking?.kind === 'stone'
      ? `stone:${blocking.row}:${blocking.col}`
      : blocking?.kind === 'mismatch'
        ? `mismatch:${JSON.stringify([blocking.positions, blocking.missing])}`
        : null;
  return JSON.stringify([bindingKey, currentNodeId, blockingKey]);
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

const VisionSyncOverlay = ({ syncEvents, onDismiss, onExit, exitConfirmationOpen = false, onAttentionChange, sessionId, gameId = null, onRefreshState, onStateUpdate, boardSize, playerToMove, currentNodeId, platformPendingStone = null, suppressBoardLost = false }: VisionSyncOverlayProps) => {
  const { t } = useTranslation();
  const { speak, stop } = useVoice();

  // -- Toast state ----------------------------------------------------------
  const [toastOpen, setToastOpen] = useState(false);
  const [toastConfig, setToastConfig] = useState<ToastConfig | null>(null);

  const [recovery, commitRecovery] = useState<RecoveryState>(initialRecoveryState);
  const recoveryRef = useRef(recovery);
  const setRecovery = useCallback((action: RecoveryState | ((state: RecoveryState) => RecoveryState)) => {
    const next = typeof action === 'function' ? action(recoveryRef.current) : action;
    recoveryRef.current = next;
    commitRecovery(next);
  }, []);
  const [checkState, setCheckState] = useState<{ scope: string; pending: boolean; error: string | null } | null>(null);
  const [conflictPick, setConflictPick] = useState<{ scope: string; cell: [number, number] } | null>(null);
  const [reviewAction, setReviewAction] = useState<{ scope: string; pending: boolean; error: string | null } | null>(null);
  const reviewPendingRef = useRef<string | null>(null);
  const bindingKey = JSON.stringify([sessionId, gameId]);
  const bindingRef = useRef({ key: bindingKey, sessionId, gameId, onRefreshState, onStateUpdate });
  bindingRef.current = { key: bindingKey, sessionId, gameId, onRefreshState, onStateUpdate };
  const previousBindingRef = useRef(bindingKey);
  const mountedRef = useRef(true);
  const activeCheckRef = useRef<{ binding: string; mismatch: string; scope: string } | null>(null);
  const automaticCheckRef = useRef<string | null>(null);
  const resolvedMismatchRef = useRef<{ key: string; until: number } | null>(null);
  const spokenRecoveryRef = useRef<string | null>(null);
  const deniedMismatchRef = useRef<{ key: string; until: number } | null>(null);
  const stoneRecovery = recovery.blocking?.kind === 'stone' ? recovery.blocking : null;
  const mismatchRecovery = recovery.blocking?.kind === 'mismatch' ? recovery.blocking : null;
  const reviewScopeKey = buildReviewScopeKey(bindingKey, currentNodeId, recovery.blocking);
  const reviewScopeRef = useRef(reviewScopeKey);
  useEffect(() => {
    reviewScopeRef.current = reviewScopeKey;
    // eslint-disable-next-line react-hooks/set-state-in-effect -- clear stale mismatch check state when review scope changes
    setCheckState((prev) => (prev && prev.scope !== reviewScopeKey ? null : prev));
  }, [reviewScopeKey]);
  const conflictSelection = conflictPick?.scope === reviewScopeKey ? conflictPick.cell : null;
  const reviewState = reviewAction?.scope === reviewScopeKey
    ? { pending: reviewAction.pending, error: reviewAction.error }
    : { pending: false, error: null };
  const activeCheckState = checkState?.scope === reviewScopeKey
    ? { pending: checkState.pending, error: checkState.error }
    : { pending: false, error: null };
  const recoveryVoiceName: VoiceName | null = stoneRecovery
    ? stoneRecovery.unbacked ? 'stone_offcenter' : 'suspected_move'
    : mismatchRecovery ? 'board_mismatch' : null;
  const recoveryVoiceIdentity = stoneRecovery && recoveryVoiceName
    ? `${recoveryVoiceName}:${stoneRecovery.row}:${stoneRecovery.col}:${stoneRecovery.from?.[0] ?? '-'}:${stoneRecovery.from?.[1] ?? '-'}`
    : mismatchRecovery ? `board_mismatch:${JSON.stringify(mismatchRecovery.positions)}:${JSON.stringify(mismatchRecovery.missing)}` : null;

  useEffect(() => {
    const blocking = recovery.blocking;
    const points = blocking?.kind === 'mismatch'
      ? [...blocking.positions, ...blocking.missing].map(([row, col]) => ({ row, col }))
      : blocking?.kind === 'capture' ? blocking.positions.map(({ row, col }) => ({ row, col }))
        : blocking?.kind === 'conflict' ? blocking.candidates.map(([row, col]) => ({ row, col }))
          : blocking?.kind === 'stone' ? [{ row: blocking.row, col: blocking.col }] : [];
    onAttentionChange?.(points);
    return () => onAttentionChange?.([]);
  }, [recovery.blocking, onAttentionChange]);

  // -- Modal: board_lost (>10s persistent) ----------------------------------
  const [boardLostOpen, setBoardLostOpen] = useState(false);
  const boardLostTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const boardLostActiveRef = useRef(false);
  const boardLostPersistentRef = useRef(false);

  // `useVisionSync` trims history to 100 items, so an array index is not stable.
  const lastProcessedSeqRef = useRef(-1);
  const currentNodeIdRef = useRef(currentNodeId);

  // -- Close helpers --------------------------------------------------------
  const closeToast = useCallback(() => setToastOpen(false), []);

  // -- Board mismatch dialog callbacks ---------------------------------------
  const handleAdoptObserved = useCallback(async (x: number, y: number) => {
    if (!sessionId) {
      setRecovery((state) => ({ ...state, blocking: null }));
      return;
    }
    if (currentNodeId === null) {
      API.playMove(sessionId, { x, y }).catch(() => undefined);
      setRecovery((state) => ({ ...state, blocking: null }));
      return;
    }
    const attemptScope = reviewScopeKey;
    if (reviewPendingRef.current === attemptScope) return;
    const mismatch = recoveryRef.current.blocking;
    const observedColor = mismatch?.kind === 'mismatch' ? mismatch.positions[0]?.[2] : undefined;
    const expectedColor = colorToLetter(observedColor, playerToMove);
    reviewPendingRef.current = attemptScope;
    setCheckState({ scope: attemptScope, pending: true, error: null });
    try {
      const res = await API.visionConfirmReviewMove({
        session_id: sessionId,
        coords: [x, y],
        expected_node_id: currentNodeId,
        ...(expectedColor ? { expected_color: expectedColor } : {}),
        source: 'vision_mismatch_adopt',
      });
      if (!mountedRef.current || reviewScopeRef.current !== attemptScope) return;
      if (res?.state) bindingRef.current.onStateUpdate?.(res.state);
      setCheckState(null);
      setRecovery((state) => ({ ...state, blocking: null }));
    } catch {
      if (!mountedRef.current || reviewScopeRef.current !== attemptScope) return;
      setCheckState({
        scope: attemptScope,
        pending: false,
        error: t('vision:review_confirm_failed', '落子确认未通过，请重新核对或重新识别'),
      });
    } finally {
      if (reviewPendingRef.current === attemptScope) reviewPendingRef.current = null;
    }
  }, [sessionId, currentNodeId, playerToMove, reviewScopeKey, setRecovery, t]);

  const handleMismatchRestored = useCallback(async (automatic = false) => {
    const mismatch = recoveryRef.current.blocking;
    if (mismatch?.kind !== 'mismatch') return;
    const key = JSON.stringify([mismatch.positions, mismatch.missing]);
    const binding = bindingRef.current;
    const attemptScope = buildReviewScopeKey(binding.key, currentNodeIdRef.current, mismatch);
    const automaticKey = `${binding.key}:${key}`;
    if (activeCheckRef.current?.binding === binding.key && activeCheckRef.current.mismatch === key && activeCheckRef.current.scope === attemptScope) return;
    if (automatic && automaticCheckRef.current === automaticKey) return;
    automaticCheckRef.current = automaticKey;
    const attempt = { binding: binding.key, mismatch: key, scope: attemptScope };
    activeCheckRef.current = attempt;
    const isCurrent = () => {
      const current = recoveryRef.current.blocking;
      return mountedRef.current && activeCheckRef.current === attempt && bindingRef.current.key === attempt.binding
        && current?.kind === 'mismatch'
        && buildReviewScopeKey(bindingRef.current.key, currentNodeIdRef.current, current) === attempt.scope;
    };
    setCheckState({ scope: attemptScope, pending: true, error: null });
    try {
      if (!binding.sessionId || !binding.gameId || !binding.onRefreshState) throw new Error('Unavailable recovery scope');
      const verified = await API.visionVerifySync(binding.sessionId, binding.gameId);
      if (!isCurrent()) return;
      // HTTP 200 and placement-only acknowledgements cannot establish identity.
      if (!verified || verified.ok !== true || typeof verified.recovery_id !== 'string' || !verified.recovery_id.trim()
        || verified.session_id !== binding.sessionId || verified.game_id !== binding.gameId
        || !Number.isSafeInteger(verified.current_node_id) || verified.current_node_id < 0) {
        throw new Error('Invalid recovery acknowledgement');
      }
      const result = await binding.onRefreshState(verified);
      if (!isCurrent()) return;
      if (result !== 'applied' && result !== 'already-current') {
        activeCheckRef.current = null;
        setCheckState({ scope: attemptScope, pending: false, error: t('game:recovery_position_changed', '对局位置已变化，请重试核对盘面') });
        return;
      }
      resolvedMismatchRef.current = { key, until: Date.now() + RESOLVED_MISMATCH_GRACE_MS };
      activeCheckRef.current = null;
      setCheckState(null);
      setRecovery(state => ({ ...state, blocking: null }));
    } catch (error) {
      if (!isCurrent()) return;
      activeCheckRef.current = null;
      setCheckState({ scope: attemptScope, pending: false, error: error instanceof Error && error.message.includes('超时')
        ? t('game:recovery_timeout', '盘面核对超时，请重试')
        : t('game:recovery_failed', '盘面核对失败，请重试') });
    }
  }, [setRecovery, t]);

  const handleMismatchNotStone = useCallback((row: number, col: number) => {
    if (mismatchRecovery) {
      deniedMismatchRef.current = {
        key: JSON.stringify([mismatchRecovery.positions, mismatchRecovery.missing]),
        until: Date.now() + 10_000,
      };
    }
    activeCheckRef.current = null;
    setCheckState(null);
    API.visionDenyStone(row, col).catch(() => undefined);
    setRecovery((state) => ({ ...state, blocking: null }));
  }, [mismatchRecovery, setRecovery]);

  // -- Ambiguous move & conflict callbacks -----------------------------------
  const handleAmbiguousConfirm = useCallback(async (x: number, y: number) => {
    if (!sessionId) {
      setRecovery((state) => ({ ...state, blocking: null }));
      return;
    }
    if (currentNodeId === null) {
      API.playMove(sessionId, { x, y }).catch(() => undefined);
      setRecovery((state) => ({ ...state, blocking: null }));
      return;
    }
    const attemptScope = reviewScopeKey;
    if (reviewPendingRef.current === attemptScope) return;
    const stone = recoveryRef.current.blocking;
    const stoneInfo = stone?.kind === 'stone' ? stone : null;
    const expectedColor = colorToLetter(stoneInfo?.color, playerToMove);
    reviewPendingRef.current = attemptScope;
    setReviewAction({ scope: attemptScope, pending: true, error: null });
    try {
      const res = await API.visionConfirmReviewMove({
        session_id: sessionId,
        coords: [x, y],
        expected_node_id: stoneInfo?.expectedNodeId ?? currentNodeId,
        ...(expectedColor ? { expected_color: expectedColor } : {}),
        source: 'vision_ambiguous_confirm',
        ...(stoneInfo?.bindingEpoch !== undefined ? { binding_epoch: stoneInfo.bindingEpoch } : {}),
        ...(stoneInfo?.expectedRevision !== undefined ? { expected_revision: stoneInfo.expectedRevision } : {}),
        ...(stoneInfo?.observationSeq !== undefined ? { observation_seq: stoneInfo.observationSeq } : {}),
      });
      if (!mountedRef.current || reviewScopeRef.current !== attemptScope) return;
      if (res?.state) bindingRef.current.onStateUpdate?.(res.state);
      setReviewAction(null);
      setRecovery((state) => ({ ...state, blocking: null }));
    } catch {
      if (!mountedRef.current || reviewScopeRef.current !== attemptScope) return;
      setReviewAction({
        scope: attemptScope,
        pending: false,
        error: t('vision:review_confirm_failed', '落子确认未通过，请重新核对或重新识别'),
      });
    } finally {
      if (reviewPendingRef.current === attemptScope) reviewPendingRef.current = null;
    }
  }, [sessionId, currentNodeId, playerToMove, reviewScopeKey, setRecovery, t]);

  const handleConflictConfirm = useCallback(async () => {
    const conflict = recoveryRef.current.blocking;
    const attemptScope = reviewScopeKey;
    if (!sessionId || conflict?.kind !== 'conflict' || !conflictSelection || reviewPendingRef.current === attemptScope) return;
    const { x, y } = rcToXy(conflictSelection[0], conflictSelection[1], boardSize);
    const expectedColor = colorToLetter(conflict.color, playerToMove);
    const expectedNodeId = conflict.expectedNodeId ?? currentNodeId;
    reviewPendingRef.current = attemptScope;
    setReviewAction({ scope: attemptScope, pending: true, error: null });
    try {
      const res = await API.visionConfirmReviewMove({
        session_id: sessionId,
        coords: [x, y],
        ...(expectedNodeId !== null ? { expected_node_id: expectedNodeId } : {}),
        ...(expectedColor ? { expected_color: expectedColor } : {}),
        source: 'vision_conflict_select',
        conflict_id: conflict.conflictId,
        ...(conflict.bindingEpoch !== undefined ? { binding_epoch: conflict.bindingEpoch } : {}),
        ...(conflict.expectedRevision !== undefined ? { expected_revision: conflict.expectedRevision } : {}),
        ...(conflict.observationSeq !== undefined ? { observation_seq: conflict.observationSeq } : {}),
      });
      if (!mountedRef.current || reviewScopeRef.current !== attemptScope) return;
      if (res?.state) bindingRef.current.onStateUpdate?.(res.state);
      setConflictPick(null);
      setReviewAction(null);
      setRecovery((state) => ({ ...state, blocking: null }));
    } catch {
      if (!mountedRef.current || reviewScopeRef.current !== attemptScope) return;
      setReviewAction({
        scope: attemptScope,
        pending: false,
        error: t('vision:review_confirm_failed', '落子确认未通过，请重新核对或重新识别'),
      });
    } finally {
      if (reviewPendingRef.current === attemptScope) reviewPendingRef.current = null;
    }
  }, [sessionId, boardSize, conflictSelection, currentNodeId, playerToMove, reviewScopeKey, setRecovery, t]);

  const handleResample = useCallback(async () => {
    const attemptScope = reviewScopeKey;
    if (reviewPendingRef.current === attemptScope) return;
    const blocking = recoveryRef.current.blocking;
    const conflictId = blocking?.kind === 'conflict' ? blocking.conflictId : undefined;
    reviewPendingRef.current = attemptScope;
    setReviewAction({ scope: attemptScope, pending: true, error: null });
    try {
      const payload = sessionId || conflictId
        ? {
            ...(sessionId ? { session_id: sessionId } : {}),
            ...(conflictId ? { conflict_id: conflictId } : {}),
          }
        : undefined;
      await API.visionResampleReview(payload);
      if (!mountedRef.current || reviewScopeRef.current !== attemptScope) return;
      setConflictPick(null);
      setReviewAction(null);
      setRecovery((state) => ({ ...state, blocking: null }));
    } catch {
      if (!mountedRef.current || reviewScopeRef.current !== attemptScope) return;
      setReviewAction({
        scope: attemptScope,
        pending: false,
        error: t('vision:review_resample_failed', '重新识别失败，请再试一次'),
      });
    } finally {
      if (reviewPendingRef.current === attemptScope) reviewPendingRef.current = null;
    }
  }, [sessionId, reviewScopeKey, setRecovery, t]);

  const handleAmbiguousIgnore = useCallback(() => {
    // 「不是落子」= 用户作证那一格没有子。把那一格此刻的像素存成否认样本,只要它还长成
    // 那样就不再被识别成子;像素一变(用户真把子放上去)标签当场失效。
    //
    // 这取代了原来的 adopt='physical'。那条路是把**假阳性收进基线当成现实**,而且
    // RESET_SYNC 会顺手销毁参考帧 —— 等于用户每按一次「忽略」,就把唯一能按像素否决
    // 反光的那套证据毁掉一次,下一颗假阳性畅通无阻。
    //
    // 摆偏那一档(unbacked)不否认:那儿**确实有子**,只是没放正,按钮说的是「我挪一下」。
    // 把它记成「这儿没有子」会在用户挪正之后反过来压住那颗真子。
    if (recovery.blocking?.kind === 'stone' && !recovery.blocking.unbacked) {
      API.visionDenyStone(recovery.blocking.row, recovery.blocking.col).catch(() => undefined);
    }
    setRecovery((state) => ({ ...state, blocking: null }));
  }, [recovery.blocking]);

  useEffect(() => {
    if (previousBindingRef.current === bindingKey) return;
    previousBindingRef.current = bindingKey;
    activeCheckRef.current = null;
    automaticCheckRef.current = null;
    resolvedMismatchRef.current = null;
    deniedMismatchRef.current = null;
    // Ignore the old binding's retained event history.
    lastProcessedSeqRef.current = Math.max(-1, ...syncEvents.map(event => event.seq));
    setCheckState(null);
    setRecovery(initialRecoveryState);
  }, [bindingKey, syncEvents, setRecovery]);

  useEffect(() => {
    if (currentNodeIdRef.current === currentNodeId) return;
    currentNodeIdRef.current = currentNodeId;
    activeCheckRef.current = null;
    // eslint-disable-next-line react-hooks/set-state-in-effect -- node change clears an in-flight recognition candidate
    setCheckState(null);
    setRecovery((state) => reduceRecoveryState(state, { kind: 'node_advanced' }));
  }, [currentNodeId, setRecovery]);

  useEffect(() => {
    if (recoveryVoiceIdentity === null || recoveryVoiceName === null) {
      if (spokenRecoveryRef.current !== null) stop();
      spokenRecoveryRef.current = null;
      return;
    }
    if (spokenRecoveryRef.current === recoveryVoiceIdentity) return;

    spokenRecoveryRef.current = recoveryVoiceIdentity;
    speak(recoveryVoiceName);
  }, [recoveryVoiceIdentity, recoveryVoiceName, speak, stop]);

  // -- Process new events ---------------------------------------------------
  useEffect(() => {
    const newEvents = syncEvents.filter((event) => event.seq > lastProcessedSeqRef.current);
    if (newEvents.length === 0) return;

    const nowMs = Date.now();
    let shouldVerify = false;
    const nextRecovery = newEvents.reduce((next, event) => {
      if (event.type === 'synced' || event.type === 'move_pending') deniedMismatchRef.current = null;
      if (event.type === 'move_pending') {
        resolvedMismatchRef.current = null;
        automaticCheckRef.current = null;
      }
      if (event.type === 'synced' && next.blocking?.kind === 'mismatch') shouldVerify = true;
      if (event.type === 'illegal_change') {
        const key = JSON.stringify([event.data.positions ?? [], event.data.missing ?? []]);
        const resolved = resolvedMismatchRef.current;
        // Absorb queued duplicates briefly; a later loss at the same point is
        // a new recovery episode even if the game has not advanced.
        if (resolved?.key === key && nowMs < resolved.until) return next;
        if (resolved) automaticCheckRef.current = null;
        resolvedMismatchRef.current = null;
      }
      if (event.type === 'illegal_change' && deniedMismatchRef.current) {
        const key = JSON.stringify([event.data.positions ?? [], event.data.missing ?? []]);
        if (key === deniedMismatchRef.current.key && nowMs < deniedMismatchRef.current.until) return next;
        deniedMismatchRef.current = null;
      }
      return reduceRecoveryState(next, {
        kind: 'vision_event',
        event,
        nowMs,
        platformPendingStone,
        currentNodeId: currentNodeIdRef.current,
      });
    }, recoveryRef.current);
    setRecovery(nextRecovery);
    const active = activeCheckRef.current;
    if (active && (nextRecovery.blocking?.kind !== 'mismatch'
      || JSON.stringify([nextRecovery.blocking.positions, nextRecovery.blocking.missing]) !== active.mismatch)) {
      activeCheckRef.current = null;
      setCheckState(null);
    }
    if (shouldVerify) void handleMismatchRestored(true);

    for (const event of newEvents) {
      const eventType = event.type;

      // --- Toast events (non-blocking) ---
      // Only acknowledge recovery from a loss long enough to need intervention.
      // Ordinary short occlusions recover silently; duplicate events cannot start
      // a new toast after the loss episode has ended.
      if (eventType in TOAST_MAP && (eventType !== 'board_reacquired' || boardLostPersistentRef.current)) {
        const config = TOAST_MAP[eventType]!;
        setToastConfig(config);
        setToastOpen(true);
      }

      // --- Board lost tracking (show modal after 10s) ---
      if (eventType === 'board_lost') {
        if (!boardLostActiveRef.current) {
          boardLostActiveRef.current = true;
          boardLostPersistentRef.current = false;
          boardLostTimerRef.current = setTimeout(() => {
            boardLostPersistentRef.current = true;
            setBoardLostOpen(true);
          }, BOARD_LOST_THRESHOLD_MS);
        }
      }

      // Only a sync result from a readable board ends the loss episode. Move
      // candidates and other independent worker messages do not prove recovery.
      const boardReadable = eventType === 'board_reacquired' || eventType === 'synced'
        || eventType === 'illegal_change' || eventType === 'capture_pending'
        || eventType === 'captures_cleared' || eventType === 'setup_progress'
        || eventType === 'setup_complete';
      if (boardReadable && boardLostActiveRef.current) {
        boardLostActiveRef.current = false;
        boardLostPersistentRef.current = false;
        if (boardLostTimerRef.current) {
          clearTimeout(boardLostTimerRef.current);
          boardLostTimerRef.current = null;
        }
        setBoardLostOpen(false);
      }
    }

    lastProcessedSeqRef.current = Math.max(...newEvents.map((event) => event.seq));
  }, [syncEvents, platformPendingStone, setRecovery, handleMismatchRestored]);

  useEffect(() => {
    if (!recovery.pending) return;
    const delay = Math.max(0, recovery.pending.expiresAt - Date.now());
    const timer = setTimeout(() => {
      setRecovery((state) => reduceRecoveryState(state, {
        kind: 'pending_deadline',
        nowMs: Date.now(),
      }));
    }, delay);
    return () => clearTimeout(timer);
  }, [recovery.pending]);

  // Cleanup timer on unmount.
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (boardLostTimerRef.current) clearTimeout(boardLostTimerRef.current);
    };
  }, []);

  return (
    <>
      {/* ---- Non-blocking toast ---- */}
      <Snackbar
        className="kiosk-game-toast"
        open={toastOpen}
        autoHideDuration={SNACKBAR_DURATION}
        onClose={closeToast}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}
      >
        {toastConfig ? (
          <Alert
            severity={toastConfig.severity}
            icon={toastConfig.icon}
            onClose={closeToast}
            sx={{ width: '100%', fontSize: '1rem' }}
          >
            {t(toastConfig.message, toastConfig.message)}
          </Alert>
        ) : undefined}
      </Snackbar>

      {/* ---- Capture guide (blocking) ---- */}
      {!exitConfirmationOpen && recovery.blocking?.kind === 'capture' && (
        <CaptureGuide
          positions={recovery.blocking.positions}
          onExit={onExit}
          onDismiss={() => setRecovery((state) => ({ ...state, blocking: null }))}
        />
      )}

      {/* ---- Board mismatch dialog (blocking, diff + restore checklist) ---- */}
      {!exitConfirmationOpen && recovery.blocking?.kind === 'mismatch' && (
        <BoardMismatchDialog
          open
          positions={recovery.blocking.positions}
          missing={recovery.blocking.missing}
          boardSize={boardSize}
          playerToMove={playerToMove}
          onAdoptObserved={(x, y) => void handleAdoptObserved(x, y)}
          onRestored={() => void handleMismatchRestored()}
          pending={activeCheckState.pending}
          error={activeCheckState.error}
          onNotStone={handleMismatchNotStone}
          onExit={onExit}
        />
      )}

      {/* ---- Move conflict selector (blocking, competing same-color candidates) ---- */}
      {!exitConfirmationOpen && recovery.blocking?.kind === 'conflict' && (
        <MoveConflictDialog
          open
          candidates={recovery.blocking.candidates}
          color={recovery.blocking.color}
          boardSize={boardSize}
          selected={conflictSelection}
          onSelect={(cell) => setConflictPick({ scope: reviewScopeKey, cell })}
          onConfirm={() => void handleConflictConfirm()}
          onResample={() => void handleResample()}
          onExit={onExit}
          pending={reviewState.pending}
          error={reviewState.error}
        />
      )}

      {/* ---- Ambiguous move confirmation card ---- */}
      {!exitConfirmationOpen && recovery.blocking?.kind === 'stone' && (
        <AmbiguousMoveCard
          row={recovery.blocking.row}
          col={recovery.blocking.col}
          boardSize={boardSize}
          color={recovery.blocking.color}
          unbacked={recovery.blocking.unbacked}
          from={recovery.blocking.from}
          onConfirm={(x, y) => void handleAmbiguousConfirm(x, y)}
          onIgnore={handleAmbiguousIgnore}
          onResample={() => void handleResample()}
          onExit={onExit}
          pending={reviewState.pending}
          error={reviewState.error}
        />
      )}

      {/* ---- Board lost dialog (blocking, after 10s) ----
          suppressBoardLost short-circuits visibility only — the 10s timer/state machine
          above keeps running so it reflects reality once the higher-priority surface clears. */}
      {!exitConfirmationOpen && boardLostOpen && !suppressBoardLost && recovery.blocking === null && (
        <Dialog open maxWidth="xs" fullWidth className="kiosk-game-side-dialog">
          <DialogTitle sx={{ textAlign: 'center', color: 'error.main' }}>
            {t("棋盘检测异常", "棋盘检测异常")}</DialogTitle>
          <DialogContent>
            <Typography variant="body1" sx={{ textAlign: 'center', py: 1 }}>
              {t("棋盘检测异常，请检查摄像头和棋盘位置", "棋盘检测异常，请检查摄像头和棋盘位置")}</Typography>
            <Typography variant="body2" color="text.secondary" sx={{ textAlign: 'center' }}>
              {t('vision:board_lost_hint', '看一下摄像头有没有被挡住、棋盘有没有被挪动；挪动过的话要重新标定')}
            </Typography>
          </DialogContent>
          <DialogActions sx={{ justifyContent: 'center', gap: 1, pb: 2 }}>
            {onExit && (
              <Button variant="outlined" color="inherit" onClick={onExit}>
                {t('game:exit_game', '退出对局')}
              </Button>
            )}
            <Button
              variant="contained"
              onClick={() => {
                setBoardLostOpen(false);
                onDismiss?.();
              }}
            >
              {t("确定", "确定")}</Button>
          </DialogActions>
        </Dialog>
      )}
    </>
  );
};

export default VisionSyncOverlay;
