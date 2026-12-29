import { displayPlayerName } from '../../features/auth/accountDisplay';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Box, Typography, Button, CircularProgress, Alert, Dialog, DialogTitle, DialogContent, DialogContentText, DialogActions, Snackbar } from '@mui/material';
// TipsAndUpdates is intentionally NOT imported: the standalone header hint button is gone
// (AI 支招 is folded into the right-panel button in GameControlPanel). EmojiEvents is used
// by the endgame result card below.
// 顶条那三颗常亮状态灯(Videocam / GpsFixed)和 Refresh、ExitToApp 一起撤了 ——
// 标题与返回归页控条,状态显示归 L1 镜像栏。
import { EmojiEvents } from '@mui/icons-material';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useGameSession } from '../../hooks/useGameSession';
import { useAuth } from '../../context/AuthContext';
import { usePlayerRanks } from '../hooks/usePlayerRanks';
import Board, { type EngineOverlay } from '../../components/Board';
import GameControlPanel from '../components/game/GameControlPanel';
import TerritoryDialog from '../components/game/TerritoryDialog';
import LobbyGamePanel from '../components/game/LobbyGamePanel';
import { useLobbyTerritory } from '../hooks/useLobbyTerritory';
import LocalConfirmGame from '../components/game/LocalConfirmGame';
import { useLocalMoveConfirmation } from '../hooks/useLocalMoveConfirmation';
import { KioskPagebar } from '../shell/KioskPagebar';
import { useCompanion } from '../../companion/CompanionContext';
import { colsFor, rowsFor } from '../shell/goBoard';
import KioskResultBadge from '../components/game/KioskResultBadge';
import RecalibrationModal from '../components/game/RecalibrationModal';
import GeometryCalibrationScreen from '../components/vision/GeometryCalibrationScreen';
import VisionSyncOverlay from '../components/vision/VisionSyncOverlay';
import { useVoice } from '../hooks/useVoice';
import { useOptionalGeometry } from '../context/GeometryContext';
import { useVision } from '../context/VisionContext';
import { readSessionPlayOnBoard } from '../utils/playInput';
import { usePhysicalHint } from '../hooks/usePhysicalHint';
import { useVisionSync } from '../hooks/useVisionSync';
import { useTranslation } from '../../hooks/useTranslation';
import PhysicalPlayStatusChip from '../components/physical/PhysicalPlayStatusChip';
import PhysicalSyncEscalationDialog from '../components/physical/PhysicalSyncEscalationDialog';
import EngineMoveErrorDialog from '../components/physical/EngineMoveErrorDialog';
import HintPanel from '../components/physical/HintPanel';
import { API, ApiError, isSessionGoneResponse, type HintResponse, type OwnershipPoint, type JudgePoint, type AnalysisCandidate, type AnalysisPoint, type EngineItemCounts, type GameState } from '../../api';
import { readActiveSession, writeActiveSession, clearActiveSession } from '../utils/activeSession';
import { requestFailureKind, type RequestFailureKind } from '../../utils/requestFailure';
import { failureLine } from '../components/report/reviewPresentation';
import { formatGtpCoord } from '../../utils/gtpCoord';
import { isRankedGameType } from '../../features/aiLadder/gameType';
import { useRankedTerritory } from '../../features/aiLadder/useRankedTerritory';
import { AiLadderSettlementAlert, useAiLadderSettlement } from '../../features/aiLadder/settlement';
import { useAutoCount, autoCountEligible } from '../hooks/useAutoCount';
import { countErrorMessage } from '../utils/countErrors';
import { getCurrentKioskActivityStorage } from '../storage/kioskActivityStorage';
import { useGameCelebration } from '../hooks/useGameCelebration';
import { isStrictBoxKiosk } from '../shell/boxUrls';
import { usePaidPlayPosition } from '../../features/analysis/usePaidPlayPosition';
import { KIOSK_HINT_LIMIT, legacyKioskCandidates, platformKioskCandidates } from '../../features/analysis/kioskCandidates';
import { ConsumptionQuoteDialog } from '../../features/membership/ConsumptionQuoteDialog';
import { apiFetch } from '../../utils/apiBase';

type EngineAnalysisKind = 'area' | 'options' | 'judge' | 'variation';
type EngineTerritoryResult = { ownership: OwnershipPoint[]; winrate: number; delta: number };
type EngineTerritoryView = { generation: number; phase: 'idle' | 'loading' | 'result' | 'error'; visible: boolean; result?: EngineTerritoryResult };
type AttentionPoint = { row: number; col: number }; // vision row 0 is the top edge

export interface AiTurnState {
  aiColor: 'B' | 'W' | null;
  aiThinking: boolean;
  physicalConfirming: boolean;
  showThinking: boolean;
  ladderStalled: boolean;
}

interface AiPlacementStatus {
  scopeKey: string;
  nodeId: number;
  text: string;
}

// Single-color human-seat derivation, shared by humanColor (turn enforcement / board
// gating) and the AI-placement status effect below (G2 fix). `platform_engine_color`
// (Task 1: WebKaTrain state field, "B"|"W"|null = the remote engine's color) is
// authoritative for engine games (Golaxy 人机对弈 via the genmove tunnel) — BOTH
// seats carry a bare "human" player_type literal there (`create_multiplayer_session`'s
// two update_player calls in session.py), so the
// player_type-based checks below can't tell which seat is the AI. Absent/null in
// every other game shape (local HvAI, PVP, multiplayer) — falls through unchanged.
// eslint-disable-next-line react-refresh/only-export-components
export function deriveHumanColor(gameState: GameState): 'B' | 'W' | null {
  if (gameState.game_type === 'pvp_online' || gameState.game_type === 'pvp_lobby') return gameState.platform_my_color ?? gameState.my_color ?? null;
  // Both-human (local PvP, server.py 'pvp_local'): null lets EITHER side play, so the
  // touchscreen fallback works for BOTH colors. Must precede the single-human checks
  // below, which would otherwise collapse to 'B' and block White from moving. Uses the
  // exact 'player:human' literal both seats carry in local PvP; the engine fixture's bare
  // 'human' seats don't match, so engine games still resolve via platform_engine_color.
  if (
    gameState.players_info?.B?.player_type === 'player:human' &&
    gameState.players_info?.W?.player_type === 'player:human'
  ) return null;
  if (gameState.platform_engine_color === 'B') return 'W';
  if (gameState.platform_engine_color === 'W') return 'B';
  return gameState.players_info?.B?.player_type === 'player:human' ? 'B'
    : gameState.players_info?.W?.player_type === 'player:human' ? 'W'
    : null;
}

// kiosk 按整局终局事实冻结；旧服务端回退到游标结果。
const endResultOf = (gs: GameState): string | null => gs.end_result || gs.terminal_result || null;

const readScreenFallback = (key: string): boolean => {
  try { return sessionStorage.getItem(key) === '1'; } catch { return false; }
};

// Single-owner AI-turn arbitration (state A source for B1.4). Exported as a pure
// function so it's unit-testable without rendering the page, and so B1.4 can reuse it.
// Per-color AI detection — accept BOTH literals: 'player:ai' (kiosk HvAI, server.py:723/727)
// AND bare 'ai' (multiplayer `create_multiplayer_session` + tests), PLUS the engine's color per
// `platform_engine_color` (G2 fix — engine games carry bare "human" on both seats, so
// the literal checks alone can't find the AI seat there). Do NOT infer AI from "the
// non-human color". Pure helper co-located here (not split into a new file) for unit
// testability; deliberate, not a component — see GamePage.test.tsx.
// eslint-disable-next-line react-refresh/only-export-components
export function deriveAiTurnState(gameState: GameState, latestEventType: string | null | undefined): AiTurnState {
  const isAI = (c: 'B' | 'W') => {
    const pt = gameState.players_info[c].player_type;
    return pt === 'player:ai' || pt === 'ai' || c === gameState.platform_engine_color;
  };
  const aiColor = isAI('B') ? 'B' : isAI('W') ? 'W' : null;
  const aiThinking = !!aiColor && gameState.player_to_move === aiColor
    && !(endResultOf(gameState) && !gameState.awaiting_count);
  // One owner for the AI-turn indicator: while the physical layer is confirming a
  // move (chip shows 确认中), suppress the 思考中 banner so they never stack.
  const physicalConfirming = latestEventType === 'move_pending';
  // A 升降级对弈 AI that refused to move is NOT thinking, and no move is coming. Saying
  // "AI 思考中…" over a permanently stalled turn is the loading state lying about a
  // failure; the banner below says what actually happened instead.
  const ladderStalled = aiThinking && !!gameState.last_ladder_error;
  const showThinking = aiThinking && !physicalConfirming && !ladderStalled;
  return { aiColor, aiThinking, physicalConfirming, showThinking, ladderStalled };
}

interface EndgameCardProps {
  gameState: GameState;
  t: (key: string, fallback?: string) => string;
  onExit: () => void;
  onReview: () => void;
  celebrating: boolean;
  /** 升降级对弈 only: what this game did to the player's rank. null while it is
      still being fetched, and on every non-ladder game. */
}

// State C (design.md §5.1): result card + score breakdown + territory coloring (forced via
// GamePage's boardAnalysisToggles). 留在棋盘 only hides this card via LOCAL `dismissed` state —
// the game stays ended; useGameSession.handleAction has no 'resume' branch, so it is
// deliberately never called here. 确认终局 calls the `onExit` prop (GamePage's handleExit).
// `dismissed` is local rather than lifted to GamePage/reset via a useEffect, because GamePage
// remounts this component with `key={sessionId}` on every new session/game (React's
// "reset state via key" pattern — https://react.dev/learn/you-might-not-need-an-effect —
// avoids a useEffect + setState, keeping this repo's react-hooks/set-state-in-effect gate clean).
// DESCOPED: dead-stone dimming + red-X needs a backend dead_stones field + a kiosk-only
// overlay (Gate S); not shipped in this cut, and shared Board.tsx is left untouched.
const EndgameCard = ({ gameState, t, onExit, onReview, celebrating }: EndgameCardProps) => {
  const [dismissed, setDismissed] = useState(false);
  if (dismissed) return null;
  return (
    <Dialog open className="kiosk-game-side-dialog" data-testid="endgame-card" onClose={() => setDismissed(true)}>
      <DialogContent sx={{ display: 'flex', flexDirection: 'column', alignItems: 'center', gap: 1 }}>
      <EmojiEvents data-testid="result-trophy" className={celebrating ? 'game-win-trophy' : undefined}
        sx={{ color: 'primary.main', fontSize: 32 }} />
      <KioskResultBadge result={endResultOf(gameState)!} rules={gameState.ruleset} />
      {gameState.game_type === 'ai_ladder_ranked' && /^[BW]\+\d/.test(endResultOf(gameState) ?? '') && (
        <Typography variant="caption" sx={{ color: 'text.secondary', textAlign: 'center' }}>
          {t('game:ranked_ai_adjudication', '未完成棋盘由云端 AI 按中国规则估分判定')}
        </Typography>
      )}
      {/* 未识别的平台终局哨兵仍以无胜负 `Void` 收口；已知的停一手和认输会走各自语义。 */}
      {endResultOf(gameState) === 'Void' && gameState.platform_engine_color && (
        <Typography
          variant="caption"
          data-testid="endgame-no-result"
          sx={{ color: 'text.secondary', textAlign: 'center', maxWidth: 320 }}
        >
          {t('game:engine_ended_no_result', '星阵返回了无法识别的终局信号 · 这盘不判断输赢')}
        </Typography>
      )}
      {/* Score breakdown — komi + captures only (display only). Full territory-adjusted
          目/子 breakdown needs dead-stone data from the backend; deferred (Gate S). */}
      <Typography variant="caption" sx={{ color: 'text.secondary' }}>
        {t('Komi', '贴目')} {gameState.komi} · {t('Captures', '提子')} {t('game:black_short', '黑')} {gameState.prisoner_count.B} / {t('game:white_short', '白')} {gameState.prisoner_count.W}
      </Typography>
      <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap', justifyContent: 'center' }}>
        <Button variant="outlined" onClick={() => setDismissed(true)}>{t('game:stay_on_board', '留在棋盘')}</Button>
        <Button variant="outlined" onClick={onReview}>{t('Review this game', '复盘本局')}</Button>
        <Button variant="contained" onClick={onExit} sx={{ bgcolor: 'primary.main' }}>{t('Confirm result', '确认终局')}</Button>
      </Box>
      </DialogContent>
    </Dialog>
  );
};

const GamePage = ({ engineMode = false }: { engineMode?: boolean }) => {
  const navigate = useNavigate();
  const { t } = useTranslation();
  const { sessionId } = useParams<{ sessionId: string }>();
  const { token, user, isAuthenticated, isGuest, identityKey, status } = useAuth();
  const { pathname } = useLocation();
  const centralRoom = pathname.includes('/play/pvp/room/');
  const [centralUserId, setCentralUserId] = useState<number | null>(isStrictBoxKiosk ? null : user?.id ?? null);
  const [countIdentityError, setCountIdentityError] = useState(false);
  const [identityRetry, setIdentityRetry] = useState(0);
  const [countRequest, setCountRequest] = useState<{ requester_id: number; requester_name: string } | null>(null);
  const [countPending, setCountPending] = useState(false);
  const [countNotice, setCountNotice] = useState<string | null>(null);
  const [countResponding, setCountResponding] = useState(false);
  const countNoticeText = countNotice === '数子请求已被拒绝' ? t('game:count_request_rejected', '数子请求已被拒绝')
    : countNotice === '数子请求已超时' ? t('game:count_request_timeout', '数子请求已超时')
      : countNotice === '已拒绝数子请求' ? t('game:count_request_declined', '已拒绝数子请求')
        : countNotice === '回应数子请求失败，请重试' ? t('game:count_response_failed', '回应数子请求失败，请重试')
          : countNotice === '无法确认中央账号身份，暂不能处理数子请求' ? t('game:count_identity_unavailable', '无法确认中央账号身份，暂不能处理数子请求') : null;
  useEffect(() => {
    if (!centralRoom || !isAuthenticated) return;
    if (!isStrictBoxKiosk) { setCentralUserId(user?.id ?? null); return; }
    let cancelled = false;
    setCentralUserId(null);
    setCountIdentityError(false);
    apiFetch('/api/pvp/identity', { headers: token ? { Authorization: `Bearer ${token}` } : undefined, credentials: 'same-origin' })
      .then((response) => { if (!response.ok) throw new Error('identity unavailable'); return response.json(); })
      .then((data: unknown) => {
        const id = data && typeof data === 'object' ? (data as Record<string, unknown>).user_id : null;
        if (typeof id !== 'number' || !Number.isFinite(id)) throw new Error('invalid identity');
        if (!cancelled) setCentralUserId(id);
      })
      .catch(() => { if (!cancelled) setCountIdentityError(true); });
    return () => { cancelled = true; };
  }, [centralRoom, isAuthenticated, token, user?.id, identityRetry]);
  useEffect(() => {
    setCountRequest(null);
    setCountPending(false);
    setCountNotice(null);
  }, [sessionId]);
  const onCountRequest = useCallback((data: { requester_id: number; requester_name: string }) => {
    if (centralRoom) setCountRequest(data);
  }, [centralRoom]);
  const onCountRejected = useCallback(() => {
    if (!centralRoom) return;
    setCountRequest(null);
    setCountPending(false);
    setCountNotice('数子请求已被拒绝');
  }, [centralRoom]);
  const onCountTimeout = useCallback(() => {
    if (!centralRoom) return;
    setCountRequest(null);
    setCountPending(false);
    setCountNotice('数子请求已超时');
  }, [centralRoom]);
  const session = useGameSession({ token: token ?? undefined, centralRoom, deferMoveSoundUntilPaint: true,
    paintSoundFrames: 1, onCountRequest, onCountRejected, onCountTimeout });
  const paid = usePaidPlayPosition({ gameState: session.gameState, sessionId, identityKey, status, token, isGuest, engineMode });
  useEffect(() => {
    const result = session.gameEndData?.result;
    if (!centralRoom || !result) return;
    session.setGameState((current) => current ? { ...current, end_result: result, awaiting_count: false, degraded: false } : current);
  }, [centralRoom, session.gameEndData, session.setGameState]);
  useEffect(() => {
    if (!session.gameState?.end_result || session.gameState.awaiting_count) return;
    setCountRequest(null);
    setCountPending(false);
    setCountNotice(null);
  }, [session.gameState?.end_result, session.gameState?.awaiting_count]);
  const [analysisToggles, setAnalysisToggles] = useState(() => ({
    ownership: false,
    hints: false,
    numbers: false,
    coords: true,
    score: true,
  }));
  const displayAnalysisToggles = paid.active ? { ...analysisToggles,
    ownership: paid.showOwnership, score: paid.showScore,
  } : analysisToggles;

  const [showResignConfirm, setShowResignConfirm] = useState(false);
  const [showExitConfirm, setShowExitConfirm] = useState(false);
  const [resigningConfirm, setResigningConfirm] = useState(false);
  const [resigningExit, setResigningExit] = useState(false);
  // 升降级结算: what this game did to the player's rank. Asked once, when the game
  // ends, and only for a server-issued ladder game. The answer comes from the
  // server rather than from diffing two /api/ladder/me reads, because a game that
  // did not score has to be able to say so.
  const [aiPlacementStatus, setAiPlacementStatus] = useState<AiPlacementStatus | null>(null);
  const [cameraDisconnectToast, setCameraDisconnectToast] = useState(false);
  const [reminderOpen, setReminderOpen] = useState(false);
  // Lazy-init from session.physicalReminder (not a plain `useState(false)`): if the page is
  // (re)mounted while already mid-escalation, escalationOpen must be true from the very FIRST
  // render — otherwise RecalibrationModal (state B, B1.4) would compute `open=true` for one
  // frame before the effect below catches up, flashing over the escalation dialog it's
  // supposed to defer to (board-loss precedence: escalation > recalibration > board-lost).
  const [escalationOpen, setEscalationOpen] = useState(() => session.physicalReminder?.kind === 'escalation');
  const hintPositionKey = `${identityKey ?? ''}|${sessionId ?? ''}|${session.gameState?.game_id ?? ''}|${session.gameState?.current_node_id ?? ''}`;
  const [hintState, setHintState] = useState<{ key: string; data: HintResponse } | null>(null);
  const hint = hintState?.key === hintPositionKey ? hintState.data : null;
  const hintRequestRef = useRef<{ position: string } | null>(null);
  const currentHintPosition = useRef(hintPositionKey);
  currentHintPosition.current = hintPositionKey;
  const legacyCandidates = useMemo(() => hint && session.gameState
    ? legacyKioskCandidates(hint.moves, session.gameState)
    : null, [hint, session.gameState]);
  const [hintFailure, setHintError] = useState<'ranked' | 'disabled' | 'insufficient' | 'failed' | null>(null);
  const hintError = hintFailure === 'ranked' ? t('Not available in ranked games', '升降级对局不可用')
    : hintFailure === 'disabled' ? t('Hint is not enabled', '支招功能未开放')
      : hintFailure === 'insufficient' ? t('Insufficient balance', '余额不足')
        : hintFailure === 'failed' ? t('Hint failed', '支招失败，请稍后再试') : null;
  const [engineErrorToast, setEngineErrorToast] = useState(false);
  const [timeoutError, setTimeoutError] = useState<{ scope: string; reason: RequestFailureKind | 'not_delivered' } | null>(null);
  const timeoutRequestRef = useRef(false);
  const timeoutAttemptRef = useRef<{
    key: string; checks: number; retries: number; timer: number | null;
  } | null>(null);
  const timeoutState = session.gameState;
  const timeoutScope = `${sessionId}|${timeoutState?.game_id}|${timeoutState?.current_node_id}|${timeoutState?.player_to_move}|${timeoutState?.end_result}|${timeoutState?.terminal_result}|${timeoutState?.children?.length}|${timeoutState?.last_ladder_error}|${timeoutState?.game_type}|${timeoutState ? deriveHumanColor(timeoutState) : ""}`;
  const sessionIsGameOver = !!timeoutState && !!endResultOf(timeoutState) && !timeoutState.awaiting_count;
  useEffect(() => () => {
    const attempt = timeoutAttemptRef.current;
    if (attempt?.timer != null) window.clearTimeout(attempt.timer);
    timeoutAttemptRef.current = null;
  }, [timeoutScope]);

  const paidCancelRef = useRef(paid.cancel);
  useEffect(() => {
    paidCancelRef.current = paid.cancel;
  }, [paid.cancel]);

  // 终局是权威状态：若倒计时恰好落在「退出确认」或「认输/计费确认」已打开期间，不能留下看似还可继续下的旧弹窗。
  // This must stay above the loading return so the first game-state update never changes
  // GamePage's Hook sequence (a production build otherwise leaves the kiosk black).
  useEffect(() => {
    if (sessionIsGameOver) {
      setShowExitConfirm(false);
      setShowResignConfirm(false);
      setOgsNoDeadConfirm(null);
      setReminderOpen(false);
      setEscalationOpen(false);
      setCameraDisconnectToast(false);
      paidCancelRef.current();
    }
  }, [sessionIsGameOver]);

  const [countError, setCountError] = useState<{ error: unknown } | null>(null);
  // A12:数子可能要等几秒(当前手没有分数时服务端先补一次分析,上限 15 秒)。
  // ref 挡同一帧里的连点(state 要等下一次渲染才看得见),state 负责屏上那句「正在数子…」。
  const countingRef = useRef(false);
  const [counting, setCounting] = useState(false);
  const [ogsScoring, setOgsScoring] = useState<{ scope: string; status: 'sending' | 'waiting' | 'error' } | null>(null);
  const [ogsNoDeadConfirm, setOgsNoDeadConfirm] = useState<string | null>(null);
  const [onlineMoveFailure, setOnlineMoveError] = useState<'lobby' | 'conflict' | 'unavailable' | 'unconfirmed' | null>(null);
  const onlineMoveError = onlineMoveFailure === 'lobby' ? t('game:lobby_move_unconfirmed', '这手尚未确认，请核对盘面后重试')
    : onlineMoveFailure === 'conflict' ? t('game:ogs_move_conflict', 'OGS 未确认这手棋，请先核对盘面，勿重复落子')
      : onlineMoveFailure === 'unavailable' ? t('game:ogs_move_unavailable', 'OGS 暂时不可用，这手尚未确认，请检查连接')
        : onlineMoveFailure === 'unconfirmed' ? t('game:ogs_move_unconfirmed', '这手没有得到 OGS 确认，请核对后再操作') : null;
  const ogsScoringRef = useRef<string | null>(null);
  const ogsPhaseForReset = session.platformPhase ?? session.gameState?.platform_phase ?? null;
  useEffect(() => {
    ogsScoringRef.current = null;
    setOgsScoring(null);
    setOgsNoDeadConfirm(null);
  }, [sessionId, ogsPhaseForReset]);
  const [resignFailure, setResignError] = useState<RequestFailureKind | null>(null);
  const resignError = resignFailure ? failureLine(t('game:resign_failed', '认输没成'), resignFailure, t) : null;
  const [gameGoneAcknowledged, setGameGoneAcknowledged] = useState(false);
  const sessionGone = session.connectionLost === 'gone';

  // 一个信号,一处反应。三条通道(WS 关闭 / 404 / 200 session_gone)都汇进 `connectionLost`,
  // 所以这里不用关心是哪条先发现的。清 resume 指针**只在这一支**做:这局在服务端确实没了,
  // 不清的话「继续上一局」会转回这个死会话。
  useEffect(() => {
    if (!sessionGone) return;
    setShowExitConfirm(false);
    setShowResignConfirm(false);
    clearActiveSession('game');
  }, [sessionGone]);

  const [reviewError, setReviewError] = useState(false);
  const [connectionNoticeDismissed, setConnectionNoticeDismissed] = useState(false);

  // Golaxy 人机对弈 is the only engine-play platform today (§13). Revisit if/when
  // another platform gets engine-play analysis tunnels.
  const platform = 'golaxy';
  const [engineOverlay, setEngineOverlay] = useState<EngineOverlay | null>(null);
  const [activeEngineKind, setActiveEngineKind] = useState<EngineAnalysisKind | null>(null);
  const [judgeUndecided, setJudgeUndecided] = useState<{ positionKey: string; points: AttentionPoint[] } | null>(null);
  const [visionAttentionPoints, setVisionAttentionPoints] = useState<AttentionPoint[]>([]);
  const { speak, stop: stopJudgeVoice } = useVoice();
  const [insufficientKind, setInsufficientKind] = useState<EngineAnalysisKind | null>(null);
  // In-flight guard: a touchscreen double-tap must not fire two paid 星阵 analysis
  // calls before the first resolves (double quota spend + last-response-wins races).
  // Does NOT gate insufficientKind — that dialog is user-dismissed, not auto-cleared.
  const engineAnalysisPendingRef = useRef<{ kind: EngineAnalysisKind; generation: number } | null>(null);
  const territoryAccountKey = JSON.stringify([isAuthenticated, user?.id, token]);
  const engineAccountRef = useRef(territoryAccountKey);
  engineAccountRef.current = territoryAccountKey;
  const engineGameScope = JSON.stringify([territoryAccountKey, sessionId, session.gameState?.game_id]);
  const engineGameScopeRef = useRef(engineGameScope);
  engineGameScopeRef.current = engineGameScope;
  // History carries captured moves and passes; stones alone cannot identify a position.
  const territoryPositionIdentity = JSON.stringify([
    session.gameState?.history?.slice(0, (session.gameState?.current_node_index ?? 0) + 1)
      .map(({ node_id, player, move }) => [node_id, player, move]),
    session.gameState?.stones, session.gameState?.last_move, session.gameState?.is_pass,
    session.gameState?.player_to_move, session.gameState?.board_size, session.gameState?.ruleset,
    session.gameState?.komi, session.gameState?.handicap,
  ]);
  const enginePositionKey = JSON.stringify([territoryAccountKey, engineMode, sessionId,
    session.gameState?.game_id, session.gameState?.current_node_id, territoryPositionIdentity,
    session.gameState?.end_result, session.gameState?.terminal_result]);
  const enginePositionRef = useRef({ key: enginePositionKey, generation: 0 });
  if (enginePositionRef.current.key !== enginePositionKey) enginePositionRef.current = {
    key: enginePositionKey, generation: enginePositionRef.current.generation + 1,
  };
  const engineGeneration = enginePositionRef.current.generation;
  const engineMountedRef = useRef(true);
  useEffect(() => { engineMountedRef.current = true; return () => { engineMountedRef.current = false; }; }, []);
  const [engineTerritoryView, setEngineTerritoryView] = useState<EngineTerritoryView>({ generation: engineGeneration, phase: 'idle', visible: false });
  const engineTerritoryRef = useRef(engineTerritoryView);
  if (engineTerritoryRef.current.generation !== engineGeneration) engineTerritoryRef.current = { generation: engineGeneration, phase: 'idle', visible: false };
  const updateEngineTerritory = (next: EngineTerritoryView) => { engineTerritoryRef.current = next; setEngineTerritoryView(next); };
  const engineTerritory = engineTerritoryView.generation === engineGeneration ? engineTerritoryView : undefined;
  const rankedTerritory = useRankedTerritory(
    sessionId,
    !engineMode && !!session.gameState && isRankedGameType(session.gameState.game_type) && !endResultOf(session.gameState),
    session.gameState?.current_node_id,
    session.gameState?.current_node_index ?? 0,
    { accountKey: territoryAccountKey, gameId: session.gameState?.game_id, positionIdentity: territoryPositionIdentity },
  );
  // Remaining-uses badges (领地N/支招N/变化图N). null until the first fetch resolves → "—".
  const [engineItemCounts, setEngineItemCounts] = useState<EngineItemCounts | null>(null);

  const { visionStatus, isVisionEnabled, loaded: visionLoaded, refreshStatus } = useVision();

  // ── 这一局到底落在哪儿 ────────────────────────────────────────────────
  // **`isVisionEnabled` 只是设备那一段。** 2026-08-23 起开局设置屏上有一颗真的
  // 「屏幕 / 实体盘」,偏好存在 `utils/playInput.ts`;这一屏下面**每一处**实体盘 UI
  // (识别绑定、AI 落子横幅、重标定弹层、硬件故障条、识别浮层、
  // 引擎落子错误弹层)认的都得是**两段之和**,不是设备那一段。
  //
  // 偏好只在**挂载时读一次**:这一局落在哪儿是开局那一刻定的(开局设置屏上写着
  // 「开局后不可改」),中途跟着 localStorage 变会把人从一块已经摆着子的盘上赶下来。
  // 路数同理并进来 —— 盒子上那块盘是 19 路的,9 路 / 13 路的局本来就落不到盘上,
  // 而开局设置屏正是这么答的,两边不能给出两个答案。
  // 开局那一刻定下的值优先(见 `readSessionPlayOnBoard`),与 `PlayInputGuard` 读同一个函数。
  // 回落分支保留给旧记录或从房间进入的局；新开的星阵人机局也会在开局时写下 onBoard。
  const [playOnBoard] = useState(() => readSessionPlayOnBoard(pathname));
  // 本局降级刷新后仍保留；路由复用 GamePage 时，降级与锁定历史都不能带进下一局。
  const screenFallbackKey = `kiosk_screen_fallback:${sessionId ?? ''}`;
  const [physicalSession, setPhysicalSession] = useState(() => ({
    sessionId, screenFallback: readScreenFallback(screenFallbackKey), poseEverLocked: false,
  }));
  if (physicalSession.sessionId !== sessionId) {
    setPhysicalSession({ sessionId, screenFallback: readScreenFallback(screenFallbackKey), poseEverLocked: false });
  }
  const fallBackToScreen = useCallback(() => {
    try { sessionStorage.setItem(screenFallbackKey, '1'); } catch { /* 本页仍降级，刷新后可能无法保留 */ }
    setPhysicalSession((previous) => ({ ...previous, screenFallback: true }));
  }, [screenFallbackKey]);
  const localPhysicalIntent = (playOnBoard.fromSession || visionLoaded === false)
    && (pathname.includes('/pvp/local/game/') || session.gameState?.game_type === 'pvp_local');
  const physicalPlay = !physicalSession.screenFallback && (isVisionEnabled || (playOnBoard.fromSession && visionLoaded === false) || localPhysicalIntent)
    && playOnBoard.onBoard
    && (playOnBoard.fromSession || (session.gameState?.board_size?.[0] ?? 19) === 19);
  const poseEverLocked = physicalSession.poseEverLocked;
  // 初次等待识别不是棋盘移动；只在本 session 锁定过之后提醒。
  if (physicalSession.sessionId === sessionId && physicalPlay && visionStatus.poseLocked && !poseEverLocked) {
    setPhysicalSession({ ...physicalSession, poseEverLocked: true });
  }
  const { isCompanion } = useCompanion();
  const geometry = useOptionalGeometry();
  const visionSync = useVisionSync(
    physicalPlay && visionLoaded !== false ? sessionId ?? null : null,
    geometry?.completeRecalibration,
    session.gameState?.game_id,
    true,
    { manageBinding: !isCompanion, coalesceIdleSynced: true },
  );
  const hintConfirming = physicalPlay && visionSync.latestEvent?.type === 'move_pending';
  const confirmationRef = useRef({ active: false, epoch: 0 });
  if (confirmationRef.current.active !== hintConfirming) {
    confirmationRef.current = { active: hintConfirming, epoch: confirmationRef.current.epoch + 1 };
  }
  const localPhysicalGame = physicalPlay && session.gameState?.game_type === 'pvp_local';
  const recoveryScope = `${sessionId}|${session.gameState?.game_id}`;
  const geometryValid = !geometry?.status || (geometry.loaded !== false && geometry.status.phase === 'ready'
    && geometry.status.session_calibrated && geometry.status.capabilities.geometry_ready);
  const geometryReady = geometryValid && (!geometry?.status || (
    geometry.status.capabilities.recognition_ready === true && geometry.status.capabilities.model_ready !== false));
  const cameraRecognitionReady = visionLoaded !== false && visionStatus.cameraConnected
    && visionStatus.recognitionReady && geometryReady;
  const revision = geometry?.loaded !== false ? geometry?.status?.geometry_revision : undefined;
  const [localRecovery, setLocalRecovery] = useState({ scope: recoveryScope, required: false, calibration: false, revision,
    admitted: false, interrupted: false, cameraUnavailable: false, confirmationEpoch: 0 });
  const recoveryCurrent = useRef({ scope: recoveryScope, revision });
  recoveryCurrent.current = { scope: recoveryScope, revision };
  // A reload needs the current geometry, not a remembered 'ever ready' flag. Once lost,
  // recovery stays blocked until the original session actually binds a new reference.
  const cameraInterrupted = localRecovery.scope === recoveryScope && localRecovery.admitted && geometryValid
    && visionLoaded !== false && !cameraRecognitionReady;
  const interrupted = (localRecovery.scope === recoveryScope && localRecovery.interrupted) || cameraInterrupted;
  const needsRecovery = localPhysicalGame && (geometry?.loaded !== false && !geometryValid
    || visionLoaded !== false && (poseEverLocked || (session.gameState?.current_node_index ?? 0) > 0)
      && !visionStatus.poseLocked && !cameraInterrupted
    || !interrupted && (visionSync.bindState === 'error'
      || (session.gameState?.current_node_index ?? 0) > 0 && session.gameState?.local_confirmation?.reason === 'unavailable'));
  const canAdmitLocal = cameraRecognitionReady && visionStatus.poseLocked && visionSync.bindState === 'ready'
    && session.gameState?.local_confirmation?.reason !== 'unavailable';
  if (localRecovery.scope !== recoveryScope) {
    setLocalRecovery({ scope: recoveryScope, required: needsRecovery, calibration: false, revision,
      admitted: canAdmitLocal, interrupted: false, cameraUnavailable: false, confirmationEpoch: 0 });
  } else if (localPhysicalGame && (needsRecovery || (localRecovery.revision !== undefined && revision !== undefined && revision !== localRecovery.revision))
    && (!localRecovery.required || revision !== localRecovery.revision)) {
    // Geometry/reference loss invalidates pending binds and confirmation replies
    // just like a device interruption; repeated polls retain this generation.
    setLocalRecovery({ ...localRecovery, required: true, revision, admitted: false, interrupted: false, cameraUnavailable: false,
      confirmationEpoch: localRecovery.confirmationEpoch + 1 });
  } else if (cameraInterrupted !== localRecovery.cameraUnavailable) {
    // Each new outage invalidates pending work, even while the previous outage
    // still awaits explicit reconfirmation. Returning ready only clears the edge.
    setLocalRecovery({ ...localRecovery, cameraUnavailable: cameraInterrupted,
      interrupted: localRecovery.interrupted || cameraInterrupted,
      confirmationEpoch: localRecovery.confirmationEpoch + (cameraInterrupted ? 1 : 0) });
  } else if (localPhysicalGame && canAdmitLocal && !localRecovery.required && !localRecovery.admitted) {
    setLocalRecovery({ ...localRecovery, admitted: true, revision });
  } else if (localRecovery.revision === undefined && revision !== undefined) {
    setLocalRecovery({ ...localRecovery, revision });
  }
  const localRecoveryBlocked = localPhysicalGame && (localRecovery.required || needsRecovery || !geometryReady);
  const retryLocalRecovery = async () => {
    const scope = recoveryScope;
    await geometry?.refresh();
    await refreshStatus();
    if (recoveryCurrent.current.scope !== scope) return false;
    const bindRevision = recoveryCurrent.current.revision;
    const bound = await visionSync.retryBind();
    if (!bound || recoveryCurrent.current.scope !== scope || recoveryCurrent.current.revision !== bindRevision || !sessionId) return false;
    // Bind publishes readiness, but its WebSocket state can arrive later. Read the
    // authoritative snapshot before clearing an unavailable reference or paused clock.
    const response = await API.getState(sessionId, token ?? undefined);
    if (recoveryCurrent.current.scope !== scope || recoveryCurrent.current.revision !== bindRevision
      || response.state.game_id !== session.gameState?.game_id || response.state.local_confirmation?.reason === 'unavailable') return false;
    // Geometry can be ready before bind has prepared this game's reference. Publish
    // post-bind hardware snapshots before clearing recovery, so an older unlocked
    // pose cannot re-arm the recovery latch on the next render.
    const [boundGeometry, boundVision] = await Promise.all([geometry?.refresh(), refreshStatus()]);
    if (recoveryCurrent.current.scope !== scope || recoveryCurrent.current.revision !== bindRevision
      || !boundGeometry || boundGeometry.geometry_revision !== bindRevision || boundGeometry.phase !== 'ready'
      || !boundGeometry.session_calibrated || !boundGeometry.capabilities.geometry_ready
      || !boundGeometry.capabilities.recognition_ready || boundGeometry.capabilities.model_ready === false
      || !boundVision?.cameraConnected || !boundVision.poseLocked || !boundVision.recognitionReady
      || boundVision.boundSessionId !== sessionId) return false;
    session.setGameState(response.state);
    setLocalRecovery(previous => ({ scope, required: false, calibration: false, revision: bindRevision,
      admitted: true, interrupted: false, cameraUnavailable: false, confirmationEpoch: previous.confirmationEpoch }));
    return true;
  };
  const physicalPreparation = cameraInterrupted ? 'preparing'
    : visionSync.bindState === 'error' || (localPhysicalGame && (localRecovery.required || needsRecovery)) ? 'error'
    : visionSync.bindState === 'ready' && cameraRecognitionReady && visionStatus.poseLocked ? 'ready' : 'preparing';
  const confirmationGame = session.gameState;
  const confirmationEpoch = localRecovery.scope === recoveryScope ? localRecovery.confirmationEpoch : 0;
  const confirmationScope = `${sessionId}|${confirmationGame?.game_id}|${confirmationGame?.current_node_id}|${confirmationGame?.player_to_move}|${physicalPlay}|${confirmationEpoch}`;
  const latestConfirmationScope = useRef(confirmationScope);
  useEffect(() => { latestConfirmationScope.current = confirmationScope; }, [confirmationScope]);
  // Screen play must count thinking/selection time, including on a camera-enabled box.
  // The ready operation is idempotent; a reload or transport retry never restarts the clock.
  const readyLocalScreen = useRef<{ key: string; promise: Promise<unknown> } | null>(null);
  const readyGameId = confirmationGame?.game_id;
  const screenConfirmation = !physicalPlay && confirmationGame?.game_type === 'pvp_local'
    && confirmationGame.local_confirmation?.enabled === true && !sessionIsGameOver && !confirmationGame.awaiting_count;
  useEffect(() => {
    if (!screenConfirmation || !sessionId || !readyGameId) return;
    const key = `${sessionId}|${readyGameId}`;
    const scope = latestConfirmationScope.current;
    const promise = API.readyLocalGame(sessionId, readyGameId, 'screen', token ?? undefined);
    readyLocalScreen.current = { key, promise };
    void promise.then((response) => {
      // Ready may finish before the game WebSocket is connected; apply its clock
      // snapshot so the first player's display also starts immediately.
      if (latestConfirmationScope.current === scope) session.setGameState(response.state);
    }).catch(() => {
      if (readyLocalScreen.current?.promise === promise) readyLocalScreen.current = null;
    });
  }, [screenConfirmation, sessionId, readyGameId, token, session.connectionLost, session.setGameState]);
  const localConfirmation = useLocalMoveConfirmation({
    scope: confirmationScope,
    input: physicalPlay ? 'physical' : 'screen',
    enabled: confirmationGame?.game_type === 'pvp_local' && confirmationGame.local_confirmation?.enabled === true
      && !sessionIsGameOver && !confirmationGame.awaiting_count && !session.connectionLost
      && (!physicalPlay || physicalPreparation === 'ready'),
    recognizing: !session.connectionLost && confirmationGame?.local_confirmation?.status === 'recognizing',
    submit: async (request) => {
      if (!sessionId || !confirmationGame) throw new Error('No active game');
      if (!physicalPlay) {
        const key = `${sessionId}|${confirmationGame.game_id}`;
        if (readyLocalScreen.current?.key === key) await readyLocalScreen.current.promise;
        else await API.readyLocalGame(sessionId, confirmationGame.game_id, 'screen', token ?? undefined);
      }
      try {
        if (physicalPlay && request.action === 'move' && !isCompanion) {
          // A ready same-game bind preserves its reference and clock, and clears
          // the interrupted window's unavailable result before a new confirmation.
          await API.visionBind(sessionId);
        }
        if (latestConfirmationScope.current !== confirmationScope) throw new Error('Confirmation scope changed');
        const response = await API.confirmLocalMove({ ...request, session_id: sessionId,
          expected_game_id: confirmationGame.game_id, expected_node_id: confirmationGame.current_node_id,
          color: confirmationGame.player_to_move === 'W' ? 'W' : 'B' }, token ?? undefined);
        if (latestConfirmationScope.current === confirmationScope) session.setGameState(response.state);
        return response;
      } finally {
        if (physicalPlay) setLocalRecovery(previous => previous.scope === recoveryScope && previous.confirmationEpoch === confirmationEpoch
          ? { ...previous, interrupted: false } : previous);
      }
    },
  });

  // Exact-board acknowledgements can race the game-state WebSocket in either order.
  // Keep a small versioned cache and consume the vision stream by monotonic `seq`
  // rather than array position (the hook trims its rolling window at 100 events).
  const acknowledgedNodeIdsRef = useRef(new Set<number>());
  const acknowledgedNodeOrderRef = useRef<number[]>([]);
  const lastProcessedVisionSeqRef = useRef<number | null>(null);
  const ignoredVisionEventsRef = useRef<typeof visionSync.syncEvents | null>(null);
  const staleGameStateAfterSessionChangeRef = useRef<GameState | null>(null);
  const visionBindingKey = physicalPlay ? sessionId ?? null : null;
  const visionBindingKeyRef = useRef(visionBindingKey);
  const visionConnectedRef = useRef(visionSync.connected);

  useEffect(() => {
    const bindingChanged = visionBindingKeyRef.current !== visionBindingKey;
    const reconnected = visionConnectedRef.current === false && visionSync.connected === true;
    if (bindingChanged || reconnected) {
      acknowledgedNodeIdsRef.current.clear();
      acknowledgedNodeOrderRef.current = [];
      if (bindingChanged) {
        const changedBetweenSessions = visionBindingKeyRef.current !== null && visionBindingKey !== null;
        lastProcessedVisionSeqRef.current = null;
        // useVisionSync clears its list after a binding change. Ignore this render's
        // previous-binding array so an old acknowledgement cannot leak into the new session.
        ignoredVisionEventsRef.current = visionSync.syncEvents;
        staleGameStateAfterSessionChangeRef.current = changedBetweenSessions ? session.gameState : null;
        setAiPlacementStatus(null);
      }
    }
    visionBindingKeyRef.current = visionBindingKey;
    visionConnectedRef.current = visionSync.connected;
  }, [visionBindingKey, visionSync.connected, visionSync.syncEvents]);

  const applySyncedAcknowledgement = useCallback((event: { seq?: number; type: string; data: Record<string, unknown> }) => {
    if (typeof event.seq === 'number') {
      if (lastProcessedVisionSeqRef.current !== null && event.seq <= lastProcessedVisionSeqRef.current) return;
      lastProcessedVisionSeqRef.current = event.seq;
    }
    const expectedNodeId = event.type === 'synced' ? event.data.expected_node_id : undefined;
    if (typeof expectedNodeId !== 'number') return;
    if (!acknowledgedNodeIdsRef.current.has(expectedNodeId)) {
      acknowledgedNodeIdsRef.current.add(expectedNodeId);
      acknowledgedNodeOrderRef.current.push(expectedNodeId);
      while (acknowledgedNodeOrderRef.current.length > 128) {
        const expired = acknowledgedNodeOrderRef.current.shift();
        if (expired !== undefined) acknowledgedNodeIdsRef.current.delete(expired);
      }
    }
    setAiPlacementStatus((current) => current?.nodeId === expectedNodeId ? null : current);
  }, []);

  useEffect(() => {
    if (typeof visionSync.subscribe !== 'function') return;
    return visionSync.subscribe(applySyncedAcknowledgement);
  }, [visionSync.subscribe, applySyncedAcknowledgement]);

  useEffect(() => {
    if (visionSync.syncEvents === ignoredVisionEventsRef.current) return;
    ignoredVisionEventsRef.current = null;

    const newEvents = visionSync.syncEvents
      .filter((event) => typeof event.seq === 'number'
        && (lastProcessedVisionSeqRef.current === null || event.seq > lastProcessedVisionSeqRef.current))
      .sort((a, b) => a.seq - b.seq);
    for (const event of newEvents) {
      applySyncedAcknowledgement(event);
    }
  }, [visionSync.syncEvents, applySyncedAcknowledgement]);

  useEffect(() => {
    if (!session.physicalReminder) return;
    if (session.physicalReminder.kind === 'escalation') setEscalationOpen(true);
    else setReminderOpen(true);
  }, [session.physicalReminder]);

  useEffect(() => {
    if (sessionId) session.setSessionId(sessionId);
  }, [sessionId]);

  // activeSession write-on-load / clear-on-end (design.md §5.1: 继续上一局 clears on end).
  // Covers ai/pvp/cross entry routes uniformly.
  useEffect(() => {
    const gs = session.gameState;
    if (!gs || !sessionId) return;
    if (endResultOf(gs) && !gs.awaiting_count) { clearActiveSession('game'); return; }
    const route = window.location.pathname;
    const previous = readActiveSession('game');
    writeActiveSession({
      kind: 'game',
      label: `${displayPlayerName(gs.players_info.B, t('auth:account_label', '账号'))} vs ${displayPlayerName(gs.players_info.W, t('auth:account_label', '账号'))}`,
      route,
      ts: Date.now(),
      ...(previous?.route === route && typeof previous.onBoard === 'boolean' ? { onBoard: previous.onBoard } : {}),
    });
  }, [session.gameState?.current_node_id, session.gameState?.end_result, session.gameState?.terminal_result, sessionId]);

  // 没有取到局面且请求失败时，清掉失效的「继续上一局」入口。
  // 已有局面后的连接错误由对局屏处理，不切换成打不开状态。
  const loadFailed = !session.gameState && !!session.error && session.connectionLost !== 'central';
  useEffect(() => {
    if (loadFailed) clearActiveSession('game');
  }, [loadFailed]);

  // AI move placement instruction. Keep scope, causal node and text together so a
  // late render from another game/session can never surface stale coordinates.
  useEffect(() => {
    if (!physicalPlay || !session.gameState) {
      setAiPlacementStatus(null);
      return;
    }
    const gs = session.gameState;
    if (gs === staleGameStateAfterSessionChangeRef.current) {
      setAiPlacementStatus(null);
      return;
    }
    staleGameStateAfterSessionChangeRef.current = null;
    const human = deriveHumanColor(gs);
    const ai = deriveAiTurnState(gs, null).aiColor;
    if (!gs.last_move || endResultOf(gs) || !human || !ai || gs.player_to_move !== human) {
      setAiPlacementStatus(null);
      return;
    }
    const nodeId = gs.current_node_id;
    if (acknowledgedNodeIdsRef.current.has(nodeId)) {
      setAiPlacementStatus((current) => current?.nodeId === nodeId ? null : current);
      return;
    }
    const scopeKey = `${sessionId ?? ''}|${gs.game_id}`;
    const coord = formatGtpCoord(gs.last_move[0], gs.last_move[1], gs.board_size[0]);
    const text = `${t('AI played', 'AI 已落子')} ${coord} · ${ai === 'B'
      ? t('place the black stone at the matching point on the board', '请在实体棋盘对应交叉点摆放黑子')
      : t('place the white stone at the matching point on the board', '请在实体棋盘对应交叉点摆放白子')}`;
    setAiPlacementStatus((current) => current?.scopeKey === scopeKey && current.nodeId === nodeId && current.text === text
      ? current
      : { scopeKey, nodeId, text });
  }, [physicalPlay, session.gameState?.current_node_id, session.gameState?.game_id,
    session.gameState?.end_result, session.gameState?.terminal_result, sessionId, t]);

  // Camera disconnect fallback
  useEffect(() => {
    if (physicalPlay && !visionStatus.cameraConnected) {
      setCameraDisconnectToast(true);
    }
  }, [physicalPlay, visionStatus.cameraConnected]);

  // Invalidate the 星阵 analysis overlay when the board position advances (a move
  // played, human or AI) — otherwise stale 领地/支招/变化图 markers keep drawing over
  // the new position and the button stays stuck "active". Keyed on position identity
  // only, so it never fires on unrelated re-renders. Does NOT touch insufficientKind —
  // that dialog is dismissed by the user, not by position changes. engineMode only.
  useEffect(() => {
    setEngineOverlay(null);
    engineTerritoryRef.current = { generation: enginePositionRef.current.generation, phase: 'idle', visible: false };
    setEngineTerritoryView(engineTerritoryRef.current);
    setActiveEngineKind(null);
    setJudgeUndecided(null);
    stopJudgeVoice();
  }, [enginePositionKey, stopJudgeVoice]);

  // Analysis is authorized by a tool click. Position changes never purchase an analysis.
  const gs = session.gameState;
  const lobbyTerritory = useLobbyTerritory({
    sessionId, gameId: gs?.game_id, nodeId: gs?.current_node_id,
    moveCount: gs?.current_node_index ?? 0, boardSize: gs?.board_size, token: token ?? undefined,
    enabled: gs?.game_type === 'pvp_lobby' && !!(gs.platform_my_color ?? gs.my_color) && session.connected === true && !session.connectionLost
      && !endResultOf(gs) && !gs.awaiting_count && !countPending && !countRequest && !counting,
  });

  // 双 pass 之后自动数子(v2-design §3.4)。只给本地对局与人机自由对弈(`autoCountEligible`);
  // 判据取服务端下发的 `awaiting_count`,前端不自己数 pass。
  const autoCount = useAutoCount({
    sessionId,
    awaitingCount: !!gs && !!gs.awaiting_count && autoCountEligible(gs, engineMode),
    nodeId: gs?.current_node_id,
    onState: session.setGameState,
  });

  const physicalHintScope = physicalPlay && !hintConfirming && !sessionIsGameOver
    && !session.connectionLost && session.connected !== false && !!visionStatus.cameraConnected
    ? hintPositionKey : null;
  const { claim: claimPhysicalHint, release: releasePhysicalHint } = usePhysicalHint(physicalHintScope, token);
  const claimLiveHint = useCallback(() => {
    const gameId = gs?.game_id, nodeId = gs?.current_node_id;
    if (!gameId || !nodeId) return undefined;
    const lease = claimPhysicalHint();
    return lease && { ...lease, game_id: gameId, current_node_id: nodeId };
  }, [claimPhysicalHint, gs?.game_id, gs?.current_node_id]);

  const closeHint = useCallback(() => {
    setHintState(null);
    if (paid.active) paid.hideHints();
    releasePhysicalHint();
  }, [paid.active, paid.hideHints, releasePhysicalHint]);

  // Drop screen candidates as soon as the physical move starts confirming.
  useEffect(() => {
    if (!hintConfirming) return;
    hintRequestRef.current = null;
    if (hint || paid.showHints) closeHint();
    if (activeEngineKind === 'options') {
      setActiveEngineKind(null);
      setEngineOverlay(null);
    }
  }, [hintConfirming, hint, paid.showHints, closeHint, activeEngineKind]);

  useEffect(() => {
    if (hintState && hintState.key !== hintPositionKey) setHintState(null);
  }, [hintState, hintPositionKey]);

  const paidHintOperation = paid.showHints && !!paid.hintCandidates?.length ? paid.operationId : null;
  const paidHintPositionKey = gs?.expected_position_key;
  useEffect(() => {
    if (!paidHintOperation || !sessionId || !paidHintPositionKey) return;
    const lease = claimLiveHint();
    if (!lease) return;
    void API.hintShow({ kind: 'paid', session_id: sessionId, position_key: paidHintPositionKey,
      operation_id: paidHintOperation, lease }, token).catch(() => undefined);
    return releasePhysicalHint;
  }, [paidHintOperation, paidHintPositionKey, sessionId, claimLiveHint, releasePhysicalHint, token]);

  // Remaining-道具 counts for the button badges. Account-level (not per-game),
  // so it's safe to fetch once on mount and re-fetch after each analysis settles
  // (each call consumes a use; 7003 means it hit 0). Best-effort: a failed fetch
  // leaves the prior counts (or null → "—") and never blocks play.
  const refreshItemCounts = useCallback(async () => {
    if (!engineMode || !isAuthenticated) return;
    try {
      const counts = await API.platformEngineItems(platform, token);
      if (engineMountedRef.current && engineAccountRef.current === territoryAccountKey) setEngineItemCounts(counts);
    } catch (e) {
      console.error(e);
    }
  }, [engineMode, isAuthenticated, token, territoryAccountKey]);

  useEffect(() => {
    setEngineItemCounts(null);
    void refreshItemCounts();
  }, [refreshItemCounts]);

  const settlementFeedback = useAiLadderSettlement(
    sessionId, session.gameState?.game_type, session.gameState?.end_result, token ?? undefined,
    String(user?.id ?? user?.username ?? 'anonymous'),
  );
  const playerRanks = usePlayerRanks({ sessionId, gameState: session.gameState, user, token, isAuthenticated, isGuest, engineMode, lobbyRoom: centralRoom,
    settlement: settlementFeedback?.status && settlementFeedback.kind !== 'pending' && settlementFeedback.kind !== 'error'
      ? JSON.stringify(settlementFeedback.status.placement_state) : '',
  });
  const celebrating = useGameCelebration(
    sessionId, session.gameState, session.gameState ? deriveHumanColor(session.gameState) : null,
  );

  if (centralRoom && session.connectionLost === 'central') {
    return <Box data-testid="central-room-disconnected" sx={{ display: 'flex', flexDirection: 'column',
      alignItems: 'center', justifyContent: 'center', gap: 2, height: '100%', px: 4, textAlign: 'center' }}>
      <Typography sx={{ fontSize: 28 }}>{t('game:central_disconnected', '中央连接中断')}</Typography>
      <Typography sx={{ color: 'text.secondary', fontSize: 18, maxWidth: 520 }}>
        {t('game:central_disconnected_body', '对局状态暂时无法确认。重新连接后会读取最新棋盘，请先不要继续落子。')}
      </Typography>
      <button type="button" className="kiosk-btn" disabled={session.reconnecting} onClick={session.reconnect}>
        {session.reconnecting ? t('game:central_reconnecting', '正在重新连接…') : t('game:central_reconnect', '重新连接')}
      </button>
      <button type="button" className="kiosk-btn kiosk-btn--secondary" onClick={() => navigate('/kiosk/play/pvp/lobby')}>
        {t('game:back_online_lobby', '返回在线大厅')}
      </button>
    </Box>;
  }

  if (!session.gameState) {
    // 盒上全屏没有浏览器后退入口，加载中和加载失败都要能回到对弈。
    return (
      <Box
        data-testid={loadFailed ? 'game-unavailable' : 'game-loading'}
        sx={{
          display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center',
          gap: 2, height: '100%', px: 4, textAlign: 'center',
        }}
      >
        {loadFailed ? (
          <>
            <Typography sx={{ color: 'text.primary', fontSize: 18, fontWeight: 600 }}>
              {t('game:unavailable_title', '这一局已经打不开了')}
            </Typography>
            <Typography sx={{ color: 'text.secondary', fontSize: 14, maxWidth: 520 }}>
              {t('game:unavailable_reason', '可能是盒子重启过、这一局闲置太久被清理，或者它属于另一个账号。')}
            </Typography>
          </>
        ) : (
          <CircularProgress />
        )}
        <button type="button" className="kiosk-btn kiosk-btn--secondary" onClick={() => navigate('/kiosk/play')}>
          {t('game:back_to_play', '回到对弈')}
        </button>
      </Box>
    );
  }

  const gameState = paid.gameState!;
  const isGameOver = !!endResultOf(gameState) && !gameState.awaiting_count;
  // 本地对局(两个人面对面):退出 = 删会话不存谱;认输要说是哪一方(v2 D2)。
  const localGame = gameState.game_type === 'pvp_local';
  const localConfirmationLayout = localGame && !isGameOver && !gameState.awaiting_count
    && gameState.local_confirmation?.enabled === true;
  const lobbyGame = gameState.game_type === 'pvp_lobby';
  const lobbyCountRetry = lobbyGame && !!gameState.degraded && !!gameState.awaiting_count;
  const lobbyAutoCountPending = lobbyGame && !!gameState.end_result && !!gameState.awaiting_count && !gameState.degraded;
  const opponentCountRequest = lobbyGame && countRequest && centralUserId !== null
    && countRequest.requester_id !== centralUserId ? countRequest : null;
  const ogsGame = gameState.game_type === 'pvp_online';
  const onlineGame = ogsGame || lobbyGame;
  const myColor = gameState.platform_my_color ?? gameState.my_color ?? null;
  const onlinePhase = session.platformPhase ?? gameState.platform_phase ?? null;
  const ogsScoringScope = `${sessionId}|${gameState.game_id}|${onlinePhase}`;
  const activeOgsScoring = ogsScoring?.scope === ogsScoringScope ? ogsScoring : null;
  const onlineScoringPending = activeOgsScoring?.status === 'sending' || activeOgsScoring?.status === 'waiting';
  const onlineHome = lobbyGame ? '/kiosk/play/pvp/lobby' : '/kiosk/play/cross-platform/ogs';
  const boardSize = gameState.board_size[0];
  const attentionPoints = visionAttentionPoints.length > 0 ? visionAttentionPoints
    : judgeUndecided?.positionKey === enginePositionKey ? judgeUndecided.points : [];
  // 超时判负后(spec §3.3 步骤 3):`end_result` 由 `_do_timeout` 写成 `{赢家}+T`
  // (`current_node.player` = 上一手落子方 = 赢家,见 `interface.py:_do_timeout`)。
  // 只在本地对局说这句话 —— Global Constraints #1:钟/超时判负只对 `pvp_local` 生效。
  const timeoutResult = localGame && isGameOver && gameState.end_result?.endsWith('+T') ? gameState.end_result : null;
  const timeoutWinnerColor = (timeoutResult?.[0] as 'B' | 'W' | undefined) ?? null;
  const timeoutLoserColor = timeoutWinnerColor === 'B' ? 'W' : timeoutWinnerColor === 'W' ? 'B' : null;

  // 页控条标题 = **这一局是哪种对弈**,不是「张三 vs KataGo」。
  // 名字在玩家卡里各占一行(还带段位、执色、提子),标题再写一遍是把 460 宽的一行
  // 花在已经能看见的东西上;而「自由对弈 / 升降级对弈」是这一屏唯一说不出别处的事
  // (悔棋能不能用、胜率图有没有,全跟它走)。
  const gameTitle = engineMode ? t('game:golaxy_ai', '星阵围棋 · 人机')
    : gameState.game_type === 'ai_ladder_ranked' ? t('Ranked Game', '升降级对弈')
    : gameState.game_type === 'pvp_local' ? t('game:local_pvp', '本地对局')
    : onlineGame ? t('game:online_pvp', '在线对局')
    : t('Free Game', '自由对弈');
  // 副标 = **开局时定死的那几条**(路数 / 规则 / 贴目 / 让子)。它们不是过程量,
  // 写在这里一次就够,不必像上一版那样占一整条 `Game info bar`。
  // 「中国」+「规则」要连写成「中国规则」,「AGA」「Japanese」和后面那个词之间才要空格。
  const joinCjk = (a: string, b: string) =>
    /[\u3400-\u9fff]$/.test(a) && /^[\u3400-\u9fff]/.test(b) ? a + b : `${a} ${b}`;
  const gameSetupLine = [
    t('game:board_lines', '{n} 路').replace('{n}', String(boardSize)),
    joinCjk(t(gameState.ruleset, gameState.ruleset), t('Rules', '规则')),
    `${t('Komi', '贴目')} ${gameState.komi}`,
    gameState.handicap > 0
      ? t('game:handicap_n', '让 {n} 子').replace('{n}', String(gameState.handicap))
      : t('game:no_handicap', '不让子'),
  ].join(' · ');
  // Ranked/rated games forbid undo server-side (anti-cheat); hide the controls too.
  const isRanked = isRankedGameType(gameState.game_type);

  // A12:数子失败**按服务端给的原因**说话。从前一律「对局手数不足或已结束」,
  // 把盒上最常见的「这一手还没有分数」也说成了手数不够。
  const countFailureMessage = (message: string) =>
    message.includes('Cannot count before') ? t('game:count_too_early', '手数还不够，暂时不能数子')
    : message.includes('already over') ? t('game:count_game_over', '这一局已经结束了')
    : message.includes('Position changed') ? t('game:count_position_changed', '数子这几秒里局面变了，请重新数子')
    : message.includes('only allowed on the human turn') ? t('game:count_not_your_turn', '轮到你落子时才能数子')
    : message.includes('Analysis not available') ? (isRanked
      ? t('game:count_ranked_unscored', '升降级对局现在数不了子（本局不做形势分析）')
      : t('game:count_no_score', '形势分析没算出来，暂时数不了子，请稍后再试'))
    /* `game:count_failed` 在 cn PO 里是「数子没有完成」—— 那是下面状态条上那个**标签**
       (`:905` 在用),不是这里要说的**带重试建议的报错**。复用的话翻译表赢,
       屏上把「请稍后再试」吃掉。另铸一个键。 */
    : t('game:count_failed_retry', '数子没有成功，请稍后再试');


  // Determine which color the human plays (for turn enforcement). deriveHumanColor now
  // returns null for both-human local PvP so Board lets whichever side is to move play
  // (touchscreen fallback works for BOTH colors — see the helper's both-human guard).
  const humanColor = deriveHumanColor(gameState);
  const handleClockExpired = (color: 'B' | 'W') => {
    if (onlineGame) return;
    if (!sessionId || isGameOver || gameState.player_to_move !== color || gameState.children.length > 0) return;
    if (gameState.last_ladder_error || (isRanked && humanColor !== color)) return;
    const key = `${gameState.game_id}|${gameState.current_node_id}|${color}`;
    if (timeoutAttemptRef.current?.key === key) return;
    const attempt = { key, checks: 1, retries: 0, timer: null as number | null };
    timeoutAttemptRef.current = attempt;
    const expect = { expected_game_id: gameState.game_id, expected_node_id: gameState.current_node_id, color };
    const current = () => timeoutAttemptRef.current === attempt;
    const later = (ms: number) => {
      attempt.timer = window.setTimeout(() => { if (current()) void send(); }, ms);
    };
    const retryDelivery = () => {
      if (!current()) return;
      const delay = [2000, 5000, 10000][attempt.retries++];
      if (delay !== undefined) later(delay);
      else setTimeoutError({ scope: timeoutScope, reason: 'not_delivered' });
    };
    const send = async (): Promise<void> => {
      if (!current()) return;
      try {
        const res = await API.timeout(sessionId, token ?? undefined, expect);
        if (!current()) return;
        // Task 2's 200 空回执：仅 `status === 'session_gone'` 表示会话已丢失。
        if (isSessionGoneResponse(res)) {
          session.reportSessionGone();
          return;
        }
        if (res.state) session.setGameState(res.state);
        setTimeoutError(null);
      } catch (e) {
        if (!current()) return;
        if (e instanceof ApiError && (e.status === 409 || e.status === 403)) {
          try {
            const fresh = await API.getState(sessionId, token ?? undefined);
            if (!current()) return;
            if (fresh?.state) session.setGameState(fresh.state);
            if (e.message.includes('clock_not_expired') && attempt.checks < 2) {
              attempt.checks += 1;
              later(1000);
            }
          } catch { retryDelivery(); }
        } else retryDelivery();
      }
    };
    setTimeoutError(null);
    void send();
  };

  // 本地双人局沿用 v2 的简单契约：钟到点后发一次无绑定 timeout，由后端在锁内按
  // 当前局面和权威时钟核实。409/time_not_expired 带回的新状态直接用于重算；真正的
  // 网络或服务错误才提示失败。GameControlPanel 会在钟仍停在 00:00 时隔 5 秒再触发。
  const handleTimeExpired = async () => {
    if (onlineGame) return;
    if (!sessionId || timeoutRequestRef.current) return;
    timeoutRequestRef.current = true;
    try {
      const res = await API.timeout(sessionId);
      // Same gone shape as the bound-timeout `send()` above: no `.state`, and retrying
      // cannot bring an evicted session back. Report it and stop — do not clear
      // timeoutError as if the timeout had been delivered.
      if (isSessionGoneResponse(res)) {
        session.reportSessionGone();
        return;
      }
      if (res.state) session.setGameState(res.state);
      setTimeoutError(null);
    } catch (error) {
      const detail = error instanceof ApiError && error.status === 409
        ? (error.detail as { code?: string; state?: GameState } | undefined)
        : undefined;
      if (detail?.code === 'time_not_expired' && detail.state) {
        session.setGameState(detail.state);
      } else {
        setTimeoutError({ scope: timeoutScope, reason: requestFailureKind(error) });
      }
    } finally {
      timeoutRequestRef.current = false;
    }
  };

  // 本地双人局按轮到落子的一方认输，人机局始终按人的座位认输。
  const bothHuman = gameState.players_info.B.player_type === 'player:human'
    && gameState.players_info.W.player_type === 'player:human';
  const resignColor = onlineGame ? myColor : gameState.player_to_move;
  const resignSide = resignColor === 'B' ? t('game:black_side', '黑方') : t('game:white_side', '白方');
  const resignTitle = bothHuman
    ? t('game:resign_confirm_side', '{side}认输？').replace('{side}', resignSide)
    : t('Confirm resign?', '确认认输？');
  const exitResignTitle = bothHuman
    ? t('game:exit_resign_confirm_side', '对局进行中，{side}认输并退出？').replace('{side}', resignSide)
    : t('Game in progress. Resign and exit?', '对局进行中，认输并退出？');

  // showThinking is the single-owner gate for the "AI 思考中" surface (state A, B1.4).
  // aiColor also gates the physical placement status; physicalConfirming is folded
  // into showThinking already (see deriveAiTurnState) so PhysicalPlayStatusChip's 确认中
  // chip and the ai-thinking banner never stack.
  const { aiColor, showThinking, ladderStalled } = deriveAiTurnState(
    gameState,
    visionSync.latestEvent?.type ?? null,
  );
  const placementScopeKey = `${sessionId ?? ''}|${gameState.game_id}`;
  const physicalStatus = physicalPlay && aiColor !== null && aiPlacementStatus?.scopeKey === placementScopeKey
    ? aiPlacementStatus.text
    : null;

  // Board-loss precedence (state B + consolidation, B1.4): escalation is the ceiling —
  // PhysicalSyncEscalationDialog needs no suppression prop and always wins. Below it,
  // RecalibrationModal (pose specifically lost) takes priority over VisionSyncOverlay's
  // generic 10s "board detection abnormal" dialog: recalOpen both gates RecalibrationModal
  // itself (further suppressed `&& !escalationOpen`) AND feeds into VisionSyncOverlay's
  // suppressBoardLost, so at most one board-loss surface is ever visible at a time.
  const recalOpen = physicalPlay && !isGameOver && (localPhysicalGame ? localRecovery.required || needsRecovery
    : poseEverLocked && !visionStatus.poseLocked && (!geometryValid || cameraRecognitionReady));

  // State C: force territory coloring while scoring, without mutating the user's own
  // analysisToggles selection (so the toggle panel keeps reflecting their real picks).
  const boardAnalysisToggles = isGameOver && !onlineGame && !paid.active ? { ...displayAnalysisToggles, ownership: true } : displayAnalysisToggles;

  // 刻度带的字。`坐标` 关掉时给空数组 —— **带还在,只是没字**(撤了带落子区会从 460 跳成 516)。
  const rulerCols = analysisToggles.coords ? colsFor(boardSize) : [];
  const rulerRows = analysisToggles.coords ? rowsFor(boardSize) : [];

  // 硬件故障那一句。上一版是顶条上**三颗常亮的灯**;§5 说状态显示归 L1 镜像栏,L3 上没它们的位置。
  // 但「LED 掉线」在这一屏原来只有那颗灯说得出来 —— 撤了灯就等于撤了唯一的信号,那不行。
  // ⇒ 只在**真出故障时**说一句,落在开关排右端那个本来就用来解释「为什么它是灰的」的位置,
  //    平时不占地方。三条的优先级按「不修就没法下」排:摄像头 > 标定 > LED。
  //    `ledConnected === null` 是**后端没说**,不是「没连上」—— 不报(见 `GoConsoleRail`)。
  const hardwareFault = !physicalPlay ? null
    : visionStatus.cameraConnected === false ? t('vision:camera_down', '摄像头未连接 · 已转触屏')
    : poseEverLocked && visionStatus.poseLocked === false ? t('vision:pose_lost', '标定丢失 · 请重新标定')
    : visionStatus.ledConnected === false ? t('vision:led_down', 'LED 未连接 · 不再亮灯引导')
    : null;

  const sendOgsScoring = async (action: 'accept' | 'reject') => {
    if (!ogsGame || onlinePhase !== 'scoring' || !sessionId || !myColor
      || ogsScoringRef.current === ogsScoringScope) return;
    ogsScoringRef.current = ogsScoringScope;
    setOgsScoring({ scope: ogsScoringScope, status: 'sending' });
    try {
      // No trustworthy OGS dead-stone selection is available in GameState.
      // Omitting `stones` makes accept mean "no dead stones" on the backend.
      await API.platformOgsScoring(sessionId, action, token);
      setOgsScoring({ scope: ogsScoringScope, status: 'waiting' });
    } catch {
      ogsScoringRef.current = null;
      setOgsScoring({ scope: ogsScoringScope, status: 'error' });
    }
  };

  const respondToLobbyCount = async (accept: boolean) => {
    if (!sessionId || !opponentCountRequest || countResponding) return;
    setCountResponding(true);
    setCountNotice(null);
    try {
      const response = await API.respondCount(sessionId, accept, token ?? undefined);
      if (response?.state) session.setGameState(response.state);
      setCountRequest(null);
      setCountPending(false);
      if (!accept) setCountNotice('已拒绝数子请求');
    } catch {
      setCountNotice('回应数子请求失败，请重试');
    } finally {
      setCountResponding(false);
    }
  };

  const handleAction = async (action: string) => {
    if (lobbyGame && !['pass', 'resign', 'count'].includes(action)) return;
    if (lobbyAutoCountPending) return;
    if (lobbyCountRetry && action !== 'count') return;
    if (isRanked && ['undo', 'back', 'back-10', 'start'].includes(action)) return;
    if (action === 'ogs-score-accept') {
      if (ogsGame && onlinePhase === 'scoring' && !onlineScoringPending) setOgsNoDeadConfirm(ogsScoringScope);
      return;
    }
    if (action === 'ogs-score-reject') {
      await sendOgsScoring('reject');
      return;
    }
    if (onlineGame) {
      if (onlinePhase === 'finished' && action === 'resign') return;
      if (!myColor || (action === 'pass'
        && (gameState.player_to_move !== myColor
          || (onlinePhase != null && onlinePhase !== 'playing')))) return;
      if (action === 'count' && ogsGame) return;
    }
    if (action === 'resign') {
      setResignError(null);
      setShowResignConfirm(true);
      return;
    }
    if (action === 'count') {
      if (lobbyGame && centralUserId === null) {
        setCountNotice('无法确认中央账号身份，暂不能处理数子请求');
        return;
      }
      if (!sessionId || countingRef.current || (lobbyGame && countPending)) return;
      countingRef.current = true;
      setCountError(null);
      setCounting(true);
      try {
        const res = await API.requestCount(sessionId, token ?? undefined);
        if (res?.state) session.setGameState(res.state);
        if (lobbyGame && res?.status === 'pending') {
          setCountPending(true);
          setCountNotice(null);
        }
      } catch (error) {
        // 结构化原因来自本地对局 v2；旧服务端/统一终局冲突仍由字符串回退覆盖。
        setCountError({ error });
      } finally {
        countingRef.current = false;
        setCounting(false);
      }
      return;
    }
    void (async () => { try { await session.handleAction(action); } catch { /* surfaced by session.error */ } })();
  };

  const handleBoardMove = async (x: number, y: number) => {
    // 服务端允许退回历史后另开分支，kiosk 终局后只允许查看。
    if (isGameOver || lobbyAutoCountPending || lobbyCountRetry) return;
    if (localConfirmationLayout) { localConfirmation.select(x, y); return; }
    if (onlineGame && (!myColor
      || gameState.player_to_move !== myColor
      || (onlinePhase != null && onlinePhase !== 'playing'))) return;
    setOnlineMoveError(null);
    try {
      await session.onMove(x, y);
      setAiPlacementStatus(null);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409 && e.detail === 'seq_conflict') {
        return;
      }
      if (onlineGame) {
        setOnlineMoveError(lobbyGame ? 'lobby' : e instanceof ApiError && e.status === 409
          ? 'conflict'
          : e instanceof ApiError && [502, 503, 504].includes(e.status)
            ? 'unavailable'
            : 'unconfirmed');
      } else {
        console.error(e);
        if (engineMode) setEngineErrorToast(true);
      }
    }
  };

  const handleExit = () => {
    if (!isGameOver) {
      setResignError(null);
      setShowExitConfirm(true);
    } else {
      navigate(gameState.game_type === 'ai_ladder_ranked' ? '/kiosk/play/ai/setup/ranked'
        : onlineGame ? onlineHome : '/kiosk/play');
    }
  };

  // 本地对局「退出不保存」。这是 pvp_local 唯一的出口，所以 DELETE 失败也照样离开 ——
  // 删不掉时服务端状态和「卡住不让走」时完全一样(会话都还挂在进程里)，攥着用户不放清理不出
  // 任何东西，只是把 R1 那个「服务端调用失败 = 出不去」的陷阱换个触发点重演一遍。best-effort
  // 发出去就算数：`delete_session`(server.py)只做 end_session + remove_session，
  // `SessionManager.remove_session` 弹出字典、停引擎；`API.deleteSession` 这条请求本来就不持久化
  // 任何东西，所以退出弹层那句
  // 「这局还没下完，退出后不会保存」依旧成立。孤儿会话不可见也会自愈：clearActiveSession('game')
  // 杀掉「继续上一局」指针，pvp_local 从不出现在 /api/v1/games/active/multiplayer 里，
  // cleanup_expired 在 SESSION_TIMEOUT(3600s) 后照常回收它。
  const handleExitWithoutSaving = () => {
    if (sessionId) {
      API.deleteSession(sessionId).catch((error) => {
        console.warn('[game] delete-on-exit failed (best-effort, leaving anyway):', error);
      });
    }
    setShowExitConfirm(false);
    clearActiveSession('game');
    navigate('/kiosk/play');
  };

  // The dedicated 弃局 action promises that the game disappears from the session.
  // Unlike the legacy exit shortcut, do not report success or navigate if deletion fails.
  const handleAbandonLocalGame = async () => {
    if (!sessionId || !localGame || isGameOver) throw new Error('No active local game to abandon');
    await API.deleteSession(sessionId);
    clearActiveSession('game');
    navigate('/kiosk/play');
  };

  const handleLocalResign = async (color: 'B' | 'W') => {
    if (resigningConfirm) return;
    setResigningConfirm(true);
    setResignError(null);
    try {
      await session.handleAction('resign', { color });
      setShowResignConfirm(false);
    } catch (error) {
      setResignError(requestFailureKind(error));
    } finally {
      setResigningConfirm(false);
    }
  };

  // 复盘本局:终局卡与(超时判负后的)右栏状态条**共用同一个入口**(v2-plan S3-5:
  // 「有复盘本局键(复用终局已有的复盘入口)」)—— 存的是当前对局的 SGF,不是持久化的
  // user_games id(那时可能还没落库),同一份 SGF 塞进 sessionStorage 给研究页读。
  const handleReview = async () => {
    if (!sessionId) return;
    try {
      const { sgf } = await API.saveSGF(sessionId);
      getCurrentKioskActivityStorage().setItem('kioskReviewSgf', sgf);
      navigate('/kiosk/research?from=game');
    } catch (e) { console.error(e); setReviewError(true); }
  };

  // Screen-only free play supports the same private paid tools as a physical board.
  // Eligibility uses authentication and the current key; participation remains server-enforced.
  const hintVisible =
    gameState.game_type === 'free' &&
    gameState.analysis_allowed !== false &&
    (paid.active ? paid.eligible : gameState.analysis_delivered !== false);

  const handleHint = async () => {
    if (!sessionId || !hintVisible || hintConfirming || isGameOver) return;
    if (hint || paid.hintCandidates) { closeHint(); return; }
    if (paid.active) {
      if (paid.eligible) void paid.toggle('hints');
      return;
    }
    if (hintRequestRef.current?.position === hintPositionKey) {
      hintRequestRef.current = null;
      closeHint();
      return;
    }
    const request = { position: hintPositionKey };
    hintRequestRef.current = request;
    const stillCurrent = () => engineMountedRef.current && currentHintPosition.current === request.position
      && hintRequestRef.current === request;
    try {
      const lease = claimLiveHint();
      const response = await (lease ? API.hint(sessionId, KIOSK_HINT_LIMIT, lease) : API.hint(sessionId, KIOSK_HINT_LIMIT));
      if (stillCurrent()) setHintState({ key: request.position, data: response });
    } catch (e) {
      if (!stillCurrent()) return;
      const msg = String(e);
      setHintError(
        msg.includes('ranked_forbidden') ? 'ranked'
        : msg.includes('disabled') ? 'disabled'
        : msg.includes('insufficient') ? 'insufficient'
        : 'failed'
      );
    } finally {
      if (hintRequestRef.current === request) hintRequestRef.current = null;
    }
  };

  const dismissEngineTerritory = () => {
    updateEngineTerritory({ ...engineTerritoryRef.current, visible: false });
    if (activeEngineKind === 'area') {
      setActiveEngineKind(null);
      setEngineOverlay(null);
    }
  };

  // Only area keeps one current-position answer. Other engine tools retain their
  // existing request/overlay behavior and share the same single-flight guard.
  const handleEngineAnalysis = async (kind: EngineAnalysisKind, retry = false) => {
    const area = engineTerritoryRef.current;
    if (activeEngineKind === 'options') releasePhysicalHint();
    if (kind === 'area' && area.visible && !retry) { dismissEngineTerritory(); return; }
    if (engineAnalysisPendingRef.current) {
      if (kind === 'area' && engineAnalysisPendingRef.current.kind === 'area'
        && engineAnalysisPendingRef.current.generation === engineGeneration) {
        updateEngineTerritory({ ...area, visible: true });
      }
      return;
    }
    if (kind === 'area' && area.result) {
      updateEngineTerritory({ ...area, visible: true });
      setEngineOverlay({ kind: 'area', ownership: area.result.ownership });
      setActiveEngineKind('area');
      setJudgeUndecided(null);
      stopJudgeVoice();
      return;
    }
    if (activeEngineKind === kind) {
      setActiveEngineKind(null);
      setEngineOverlay(null);
      setJudgeUndecided(null);
      stopJudgeVoice();
      return;
    }
    if (!sessionId || !isAuthenticated || sessionIsGameOver || (kind === 'options' && hintConfirming)) return;
    const requestedPosition = enginePositionKey;
    const requestedGeneration = engineGeneration;
    const pending = { kind, generation: requestedGeneration };
    const requestedConfirmation = confirmationRef.current.epoch;
    const stillCurrent = () => engineMountedRef.current && enginePositionRef.current.generation === requestedGeneration
      && (kind !== 'options' || confirmationRef.current.epoch === requestedConfirmation);
    engineAnalysisPendingRef.current = pending;
    if (kind === 'area') updateEngineTerritory({ generation: requestedGeneration, phase: 'loading', visible: true });
    try {
      const lease = kind === 'options' ? claimLiveHint() : undefined;
      const res = await (lease ? API.platformEngineAnalysis(platform, sessionId, kind, token, lease)
        : API.platformEngineAnalysis(platform, sessionId, kind, token));
      // Always ask the platform for its actual balance after a call, including a
      // discarded old-position answer. Old accounts cannot overwrite new badges.
      void refreshItemCounts();
      // Preserve judge's authoritative game-end response across cursor updates,
      // while refusing a response from an old account/session/game.
      if (res.ok && kind === 'judge' && res.ended && res.state) {
        if (!engineMountedRef.current || engineGameScopeRef.current !== engineGameScope) return;
        if (res.state.game_id === session.gameState?.game_id) session.setGameState(res.state);
        setJudgeUndecided(null);
        stopJudgeVoice();
        setEngineOverlay(null);
        setActiveEngineKind(null);
        return;
      }
      if (!stillCurrent()) return;
      if (res.ok) {
        if (kind === 'area') {
          const result = res.data as EngineTerritoryResult;
          const visible = engineTerritoryRef.current.visible;
          updateEngineTerritory({ generation: requestedGeneration, phase: 'result', result, visible });
          if (!visible) return;
        }
        if (kind === 'judge') {
          const judge = res.data as { ownership: JudgePoint[]; winner: string; delta: number };
          if (judge.winner === 'U') {
            setJudgeUndecided({
              positionKey: requestedPosition,
              points: judge.ownership.filter((point) => point.owner === 'U')
                .map((point) => ({ row: session.gameState!.board_size[0] - 1 - point.row, col: point.col })),
            });
            speak('judge_undecided');
          } else {
            setJudgeUndecided(null);
            stopJudgeVoice();
          }
        } else {
          setJudgeUndecided(null);
          stopJudgeVoice();
        }
        const overlay: EngineOverlay =
          kind === 'area' ? { kind: 'area', ownership: (res.data as { ownership: OwnershipPoint[] }).ownership }
          : kind === 'options' ? { kind: 'options', candidates: (res.data as { candidates: AnalysisCandidate[] }).candidates }
          : kind === 'judge' ? { kind: 'judge', ownership: (res.data as { ownership: JudgePoint[] }).ownership }
          : { kind: 'variation', sequence: (res.data as { sequence: AnalysisPoint[] }).sequence };
        if (kind !== 'area') updateEngineTerritory({ ...engineTerritoryRef.current, visible: false });
        setEngineOverlay(overlay);
        setActiveEngineKind(kind);
      } else {
        if (kind === 'area') {
          const visible = engineTerritoryRef.current.visible;
          updateEngineTerritory({ generation: requestedGeneration, phase: 'idle', visible: false });
          if (!visible) return;
        }
        setInsufficientKind(kind);
      }
    } catch (e) {
      void refreshItemCounts();
      if (!stillCurrent()) return;
      console.error(e);
      if (kind === 'area') updateEngineTerritory({ generation: requestedGeneration, phase: 'error', visible: engineTerritoryRef.current.visible });
      else setEngineErrorToast(true);
    } finally {
      if (engineAnalysisPendingRef.current === pending) engineAnalysisPendingRef.current = null;
    }
  };

  const ENGINE_KIND_LABEL: Record<EngineAnalysisKind, string> = {
    area: t('Territory', '领地'),
    options: t('Suggest', '支招'),
    judge: t('Score', '数子'),
    variation: t('Variation Line', '变化图'),
  };

  // 右栏状态条(F4,设计稿 05 附 B/C):**开关行之上、右栏里的一块常驻区块**,不是弹出的
  // Snackbar/Alert —— 进行中与失败都不自动消失,失败那句是这一局唯一的出路说明,重试键挂在它上面。
  // 通过 `statusSlot` 传给 `GameControlPanel`,由它渲染在开关行之前(设计稿的位置)。
  const countErrorText = countError ? countError.error instanceof ApiError
    ? countErrorMessage(countError.error, t)
    : countFailureMessage(countError.error instanceof Error ? countError.error.message : '') : null;
  const statusSlot = lobbyGame && countIdentityError ? (
    <div className="gstatus" data-testid="lobby-count-identity-error" data-tone="bad" role="alert">
      <div><b>{t('game:count_identity_unavailable', '无法确认中央账号身份，暂不能处理数子请求')}</b></div>
      <button type="button" className="kiosk-btn kiosk-btn--pill" onClick={() => setIdentityRetry((n) => n + 1)}>{t('game:count_identity_retry', '重试身份')}</button>
    </div>
  ) : lobbyCountRetry ? (
    <div className="gstatus" data-testid="lobby-count-error" data-tone={counting ? undefined : 'bad'} role="alert">
      {counting && <CircularProgress size={14} />}
      <div>
        <b>{counting ? t('game:count_recounting', '正在重新数子…') : countPending ? t('game:count_waiting_opponent', '等待对方确认数子') : t('game:count_auto_failed', '自动数子失败')}</b>
        <span>{countNoticeText ?? t('game:count_result_pending', '棋局已停手，数子成功后才会显示正式结果。')}</span>
      </div>
      <button type="button" className="kiosk-btn kiosk-btn--pill" disabled={counting || countPending}
        onClick={() => { void handleAction('count'); }}>{t('game:count_retry', '重试数子')}</button>
    </div>
  ) : lobbyAutoCountPending ? (
    <div className="gstatus" data-testid="lobby-auto-count-pending" role="status">
      <div><b>{t('game:count_auto_running', '正在自动数子')}</b><span>{t('game:count_auto_pending_body', '双方已停手，结果尚未确定。请稍候。')}</span></div>
    </div>
  ) : lobbyGame && countPending ? (
    <div className="gstatus" data-testid="lobby-count-pending" role="status">
      <div><b>{t('game:count_waiting_opponent', '等待对方确认数子')}</b><span>{t('game:count_waiting_body', '对方接受后会显示正式结果。')}</span></div>
    </div>
  ) : lobbyGame && countNotice ? (
    <div className="gstatus" data-testid="lobby-count-notice" role="status"><div><b>{countNoticeText}</b></div></div>
  ) : onlineMoveError ? (
    <div className="gstatus" data-testid="ogs-move-error" data-tone="bad" role="alert">
      <div><b>{onlineMoveError}</b></div>
    </div>
  ) : activeOgsScoring ? (
    <div className="gstatus" data-testid="ogs-scoring-status" data-tone={activeOgsScoring.status === 'error' ? 'bad' : undefined}>
      {activeOgsScoring.status === 'sending' && <CircularProgress size={14} />}
      <div>
        <b>{activeOgsScoring.status === 'error'
          ? t('game:ogs_scoring_failed', 'OGS 操作未送达')
          : activeOgsScoring.status === 'sending'
            ? t('game:ogs_scoring_sending', '正在发送给 OGS…')
            : t('game:ogs_scoring_waiting', '等待 OGS 确认')}</b>
        <span>{activeOgsScoring.status === 'error'
          ? t('game:ogs_scoring_retry', '请检查连接后重试')
          : t('game:ogs_scoring_authority', '本机不提前裁定胜负')}</span>
      </div>
    </div>
  ) : (timeoutLoserColor || autoCount.status !== 'idle') ? (
    <div className="gstatus" data-testid="auto-count-status" data-tone={timeoutLoserColor || autoCount.status === 'failed' ? 'bad' : undefined}>
      {!timeoutLoserColor && autoCount.status === 'counting' && <CircularProgress size={14} />}
      <div>
        <b>
          {timeoutLoserColor
            ? (timeoutLoserColor === 'B' ? t('game:black_side', '黑方') : t('game:white_side', '白方')) + t('game:timeout_loss_suffix', '超时负')
            : autoCount.status === 'failed' ? t('game:count_failed', '数子没有完成')
            : t('game:counting', '正在数子…')}
        </b>
        <span>
          {timeoutLoserColor
            ? (timeoutWinnerColor === 'B' ? t('game:black_short', '黑') : t('game:white_short', '白')) + t('game:timeout_win_suffix', '超时胜')
              + ' · ' + t('game:move_n', '第 {n} 手').replace('{n}', String((gameState.current_node_index ?? 0) + 1))
              + ' · ' + t('game:saved_to_history', '已存进历史对局')
            : autoCount.status === 'failed' ? `${autoCount.reason} · ${t('game:check_network_retry', '检查网络后重试')}`
            : null}
        </span>
      </div>
      {(timeoutLoserColor || autoCount.status === 'failed') && (
        <button
          type="button"
          className="kiosk-btn kiosk-btn--pill"
          onClick={() => { if (timeoutLoserColor) void handleReview(); else autoCount.retry(); }}
        >
          {timeoutLoserColor ? t('Review this game', '复盘本局') : t('game:retry', '重试')}
        </button>
      )}
    </div>
  ) : null;

  const platformOptions = engineOverlay?.kind === 'options' ? engineOverlay : null;
  const rankedCandidates = isGameOver || hintConfirming ? null
    : platformOptions ? platformKioskCandidates(platformOptions.candidates, gameState)
      : hintVisible ? (paid.active ? paid.hintCandidates : legacyCandidates) : null;

  // Only visible content switches; the session hook, SGF and game identity remain mounted.
  if (localPhysicalGame && localRecovery.calibration) return <GeometryCalibrationScreen
      t={t}
    backLabel={t('local:return_original_game', '返回原局')}
    onBack={() => setLocalRecovery(previous => ({ ...previous, calibration: false }))}
    title={t('local:empty_calibration_title', '空盘标定 · 原局保留')}
    sub={t('local:empty_calibration_sub', '先拿走棋子；完成后按棋谱摆回已确认棋子，再重新检查')}
    requireRecognition
  />;

  return (
    <Box sx={{ display: 'flex', flexDirection: 'column', height: '100%', bgcolor: 'background.default', position: 'relative' }}>
      <Box sx={{ position: 'absolute', top: 8, right: 56, zIndex: 90, width: 380 }}>
        <AiLadderSettlementAlert feedback={settlementFeedback} />
      </Box>
      {/* 位置走 `.gthink`(go-screens.css)—— **居中在棋盘上,不是整页上**。
          这两块共用同一个槽(构造上互斥,见 deriveAiTurnState),所以位置也共用一个类:
          分开写过一次,结果是两处各写一遍 `left:'50%'`,改一处漏一处不会有人红。 */}
      {/* State A: AI 思考中 — jade spinner banner (design.md §5.1 state A). Single-owner
          gate via showThinking (deriveAiTurnState): suppressed for PVP (aiColor===null)
          and while the physical layer is confirming a move (move_pending), so it never
          stacks with PhysicalPlayStatusChip's 确认中 chip. Board interaction is already
          gated by playerColor={humanColor} (Board.tsx, consume-only) — no extra disable needed. */}
      {showThinking && (
        <Box data-testid="ai-thinking" className="gthink"
          sx={{ display: 'flex', alignItems: 'center', gap: 1, px: 2, py: 0.75, borderRadius: 2,
                bgcolor: 'var(--raise2)', border: '1px solid', borderColor: 'primary.main' }}>
          <CircularProgress size={16} sx={{ color: 'primary.main' }} />
          <Typography sx={{ color: 'primary.main' }}>{t('AI is thinking…', 'AI 思考中…')}</Typography>
        </Box>
      )}

      {/* The ladder AI refused to move: the engine cannot serve this rung at the strength
          its rank name promises, so it plays nothing rather than an uncalibrated move.
          Occupies the same slot as the thinking banner (they are mutually exclusive by
          construction — see deriveAiTurnState) and says the two things the player needs:
          no move is coming, and this game will not touch their rank. */}
      {ladderStalled && (
        <Box data-testid="ladder-stalled" className="gthink"
          sx={{ px: 2, py: 0.75, borderRadius: 2,
                bgcolor: 'var(--raise2)', border: '1px solid', borderColor: 'warning.main' }}>
          <Typography sx={{ color: 'warning.main', fontSize: 14, textAlign: 'center' }}>
            {t('ladder:engine_stalled', '阶梯引擎不可用，AI 无法落子 · 本局不计入升降级，请退出本局')}
          </Typography>
        </Box>
      )}

      {/*
        对局出错 —— **走浮层,不占流内高度。**
        这一屏是布局 A 的固定画布:盘 516 贴 (16,70),整屏一共就 600 高。
        原来这条是一块流内的 `<Alert>`(2026-03-26 从 galaxy 搬过来时就在),
        平时 `session.error` 是空的所以看不出问题;`dc55f32e`(对局 WS 补上凭据)让
        「实时连接被拒绝(Invalid token)」真的会填进来之后,它就成了盘上面 48+8 高的一条 ——
        **盘被顶到 y=126、底边 642 掉出 600 的屏外**,右栏一起下移。
        (`kiosk-screen-05-game.spec.ts` 的「盘顶不在 y=70」当场红,2026-08-25 逮到。)
        这一屏另外六条错都在 `Snackbar` 里,这条本来就是那六条的同类。
        ⚠️ **不自动消失**(`autoHideDuration={null}`):Fan 2026-08-21 裁过掉线 toast 这一条 ——
        连接断了是持续状态,不是一闪而过的事件。
      */}
      {/* 一次性操作失败说人话，6 秒后清除，也可手动关闭。 */}
      <Snackbar
        className="kiosk-game-toast"
        open={!!session.error && !session.connectionLost}
        autoHideDuration={6000}
        onClose={() => session.clearError()}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}
      >
        <Alert severity="error" onClose={() => session.clearError()}>
          {t('game:action_failed', '这一步没有成功，请再试一次')}
        </Alert>
      </Snackbar>

      {/* 断线持续显示。三档都是固定文案，不接 session.error —— connectionLost 一旦置位就不会自动
          清空，后续任何一次失败的 HTTP 动作都会把 ApiError 的原文写进 session.error，原来的
          fallback 分支会把它原样印在这里(R2 的泄漏点，已经封死)。'rejected' 不复述服务端给的
          1008 reason：如今只可能是 Invalid token / Session not found / Session unavailable
          之一(server.py:3156/3162/3170)，7 寸屏上没有一条是用户能采取行动的。
          'dropped' / 'gone' 都不点名对局屏当下具体哪个按钮能离开 —— 本地对局(pvp_local)的
          退出弹层只有「继续下 / 退出不保存」，没有「先离开，不认输」那个键；而 'gone' 这一档自己的
          说明弹层开着时，底下整块页面(含页控条的「退出对局」)都在遮罩之下点不到，指哪个具体按钮
          都会指错。 */}
      <Snackbar
        className="kiosk-game-toast"
        open={!!session.connectionLost && !connectionNoticeDismissed && !(isGameOver && session.connectionLost === 'dropped')}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}
      >
        <Alert severity="error" onClose={() => setConnectionNoticeDismissed(true)}>
          {session.connectionLost === 'dropped'
            ? t('game:connection_dropped', '实时连接断了，棋盘不会自动更新，可以点「退出对局」离开这一局')
            : session.connectionLost === 'gone'
              ? t('game:session_gone_notice', '这一局在服务器上已经没有了，可以离开这一页。')
              : t('game:connection_rejected', '实时连接被拒绝，棋盘不会自动更新，请重新登录后重试')}
        </Alert>
      </Snackbar>

      {physicalPlay && !isGameOver && !localConfirmationLayout && (
        <PhysicalPlayStatusChip
          key={gameState.game_id}
          latestEvent={visionSync.latestEvent}
          currentNodeId={session.gameState?.current_node_id ?? null}
          referenceStatus={visionStatus.referenceStatus}
          referenceReason={visionStatus.referenceReason}
          referenceTargetActive={visionLoaded && visionStatus.enabled && visionSync.bindState === 'ready'
            && visionStatus.boundSessionId === sessionId && visionStatus.referenceTargetNodeId != null
            && visionStatus.referenceTargetNodeId === gameState.current_node_id}
          suppressReferenceNotice={isGameOver || !!hardwareFault || !cameraRecognitionReady || !visionStatus.poseLocked
            || showThinking || ladderStalled || !!physicalStatus
            || !!session.connectionLost || recalOpen || escalationOpen || reminderOpen || cameraDisconnectToast
            || !!session.physicalEngineError || visionAttentionPoints.length > 0
            || (visionSync.setupProgress?.missing.length ?? 0) > 0 || (visionSync.setupProgress?.extra.length ?? 0) > 0}
        />
      )}

      {/* State B: RecalibrationModal (pose lost). Gated `&& !escalationOpen` so the
          escalation dialog (highest-priority board-loss surface) wins — see the
          precedence comment above recalOpen. */}
      {physicalPlay && (
        <RecalibrationModal
          gameType={session.gameState?.game_type}
          onRetryBind={localPhysicalGame ? retryLocalRecovery : undefined}
          onEmptyCalibration={localPhysicalGame ? () => setLocalRecovery(previous => ({ ...previous, calibration: true })) : undefined}
          key={localPhysicalGame ? `${recoveryScope}|${showExitConfirm}` : String(visionStatus.poseLocked)}
          open={recalOpen && !escalationOpen && !showExitConfirm && !showResignConfirm && !sessionGone}
          // Other modes keep their existing dismissal; local recovery exposes the
          // original game's exit flow and reopens after an exit is cancelled.
          onClose={localPhysicalGame ? handleExit : () => undefined}
        />
      )}

      {/* §11 布局 A:盘 516 贴 x16 + 16 + 右栏 460。三个数一个都不写死 ——
          `.kiosk-layout-a` / `.kiosk-board` 用的是 `tokens.css` 的 `--board-size` / `--content-x`。

          上一版这里是**一条 46 高的自定义顶条**(标题 + 三颗视觉状态灯 + 退出)
          加一个 `flex` 的盘/面板并排。两处不对:
            · 标题和返回属于**页控条**(§11 恒在 y70–114),不许各屏自己搭一条;
            · 三颗常亮状态灯是 **L1 镜像栏**的东西(§5),L3 上没有它们的位置。
              它们**没有白丢**:出故障时那句话落在下面开关排右端的 `.ghint` 上
              (`GameControlPanel`),平时不占地方 —— 比三颗一直亮着的灯说得还清楚。 */}
      {localConfirmationLayout ? (
        <LocalConfirmGame key={`${sessionId}|${gameState.game_id}`}
          gameState={gameState} playerRanks={playerRanks} input={physicalPlay ? 'physical' : 'screen'}
          point={localConfirmation.point} busy={localConfirmation.busy} failed={localConfirmation.failed}
          physicalPreparation={physicalPlay ? physicalPreparation : undefined}
          onRetryPreparation={!session.connectionLost && !counting && visionStatus.cameraConnected ? (localPhysicalGame ? retryLocalRecovery : visionSync.retryBind) : undefined}
          analysisToggles={analysisToggles}
          onToggle={(key) => setAnalysisToggles(prev => ({ ...prev, [key]: !prev[key as keyof typeof prev] }))}
          onSelect={handleBoardMove} onConfirm={() => { void localConfirmation.confirm(); }}
          onPass={() => { void localConfirmation.pass(); }} onCount={() => { void handleAction('count'); }}
          onResign={(color) => { void handleLocalResign(color); }} onAbandon={handleAbandonLocalGame} onExit={handleExit}
          onPaintedNode={session.acknowledgePaintedNode} onExpired={() => { void handleTimeExpired(); }}
          blocked={!!session.connectionLost || counting || (physicalPlay && (!visionStatus.cameraConnected || !visionStatus.poseLocked || localRecoveryBlocked))}
          suppressDialogs={showExitConfirm || showResignConfirm || sessionGone}
        />
      ) : <div className="kiosk-layout-a">
        <div className="kiosk-board" data-testid="game-board">
          {/* 四条 28 刻度带。`坐标` 开关关掉时**只清字、不撤带** ——
              撤了带落子区就从 460 变 516,盘会当场跳一下。 */}
          <div className="kiosk-board__ruler kiosk-board__ruler--top">
            {rulerCols.map((c) => <span key={`t${c}`}>{c}</span>)}
          </div>
          <div className="kiosk-board__ruler kiosk-board__ruler--left">
            {rulerRows.map((r) => <span key={`l${r}`}>{r}</span>)}
          </div>
          <div className="kiosk-board__play">
            <Board
              gameState={gameState}
              onMove={handleBoardMove}
              analysisToggles={boardAnalysisToggles}
              playerColor={humanColor}
              engineOverlay={lobbyGame ? lobbyTerritory.overlay : isRanked ? rankedTerritory.overlay : platformOptions && !rankedCandidates ? null : engineOverlay}
              rankedCandidates={rankedCandidates}
              externalRulers
              suppressEndResultOverlay={!!timeoutLoserColor}
              onPaintedNode={session.acknowledgePaintedNode}
            />
            {attentionPoints.map(({ row, col }) => (
              <span
                key={`${row}-${col}`}
                className="kiosk-attention-marker"
                data-testid="game-attention-marker"
                aria-label={formatGtpCoord(col, boardSize - 1 - row, boardSize)}
                style={{ left: `${(col + 0.5) / boardSize * 100}%`, top: `${(row + 0.5) / boardSize * 100}%` }}
              />
            ))}
          </div>
          <div className="kiosk-board__ruler kiosk-board__ruler--right">
            {rulerRows.map((r) => <span key={`r${r}`}>{r}</span>)}
          </div>
          <div className="kiosk-board__ruler kiosk-board__ruler--bottom">
            {rulerCols.map((c) => <span key={`b${c}`}>{c}</span>)}
          </div>
        </div>

        <div className={`kiosk-rail${lobbyGame ? ' lobby-game' : ''}`}>
          {lobbyGame ? <LobbyGamePanel
            gameState={gameState} sessionId={sessionId} playerRanks={playerRanks} setupLine={gameSetupLine} connected={session.connected === true && !session.connectionLost}
            isGameOver={isGameOver} physicalPlay={physicalPlay}
            blocked={countPending || !!opponentCountRequest} countDisabled={countIdentityError || centralUserId === null}
            counting={counting || lobbyAutoCountPending}
            statusSlot={opponentCountRequest ? <div className="gstatus" role="status"><div><b>{t('game:opponent_count_title', '对方请求数子')}</b><span>{t('game:opponent_count_status', '请选择是否结束这局。')}</span></div></div>
              : countError ? <div className="gstatus" role="alert" data-tone="bad"><div><b>{countErrorText}</b></div></div>
              : statusSlot}
            hardwareFault={hardwareFault} analysisToggles={analysisToggles}
            onToggleAnalysis={(key) => setAnalysisToggles(prev => ({ ...prev, [key]: !prev[key as keyof typeof prev] }))}
            onAction={handleAction} onExit={handleExit} territory={lobbyTerritory}
          /> : <><KioskPagebar
            testId="game-pagebar"
            backLabel={t('game:exit_game', '退出对局')}
            onBack={handleExit}
            title={gameTitle}
            sub={gameSetupLine}
          />
          <GameControlPanel
            playerRanks={playerRanks}
            onTimeout={localGame || onlineGame ? undefined : handleClockExpired}
            onTimeExpired={localGame ? handleTimeExpired : undefined}
            gameState={gameState}
            onAction={handleAction}
            onNavigate={session.onNavigate}
            analysisToggles={displayAnalysisToggles}
            onToggleAnalysis={(key) => {
              if (key === 'score' && rankedCandidates) {
                closeHint();
                if (displayAnalysisToggles.score) return;
              }
              if (paid.active && (key === 'ownership' || key === 'score')) {
                if (paid.eligible) void paid.toggle(key);
              } else {
                setAnalysisToggles(prev => ({ ...prev, [key]: !prev[key as keyof typeof prev] }));
                if ((key === 'ownership' || key === 'score') && !analysisToggles[key] && sessionId && gameState.analysis_delivered !== false) {
                  API.analyzeCurrent(sessionId).catch(() => undefined);
                }
              }
            }}
            onHint={handleHint}
            hintEnabled={hintVisible && !hintConfirming}
            hintPanel={rankedCandidates && <HintPanel moves={rankedCandidates}
              timeoutS={platformOptions ? undefined : paid.active ? 30 : hint?.timeout_s}
              onClose={platformOptions ? () => { void handleEngineAnalysis('options'); } : closeHint} />}
            analysisRequiresLogin={paid.requiresLogin}
            analysisUnavailable={paid.unavailable}
            isGameOver={isGameOver}
            isRanked={isRanked}
            territory={isRanked && !isGameOver ? {
              remaining: rankedTerritory.remaining,
              phase: rankedTerritory.phase,
              visible: rankedTerritory.visible,
              disabled: rankedTerritory.disabled,
              retrySameRequest: rankedTerritory.retrySameRequest,
              onRequest: () => { void rankedTerritory.activate(); },
            } : undefined}
            engineMode={engineMode}
            activeEngineKind={activeEngineKind}
            onEngineAnalysis={handleEngineAnalysis}
            engineItemCounts={engineItemCounts}
            hardwareFault={hardwareFault}
            physicalStatus={physicalStatus}
            counting={autoCount.status === 'counting' || counting}
            platformClock={ogsGame ? session.platformClock : null}
            platformPhase={ogsGame ? onlinePhase : null}
            onlineScoringPending={onlineScoringPending}
            statusSlot={statusSlot}
          /></>}
        </div>
      </div>

      }
      <TerritoryDialog
        source="ranked" open={isRanked && !isGameOver && rankedTerritory.visible && !showExitConfirm && !showResignConfirm && !sessionGone} phase={rankedTerritory.phase}
        lead={rankedTerritory.result?.score_lead}
        blackArea={rankedTerritory.result?.black_area} whiteArea={rankedTerritory.result?.white_area}
        quotaNote={t('game:territory_ranked_quota', '升降级本局剩余 {n} 次 · 同局面可免费复看').replace('{n}', String(rankedTerritory.remaining ?? '—'))}
        error={rankedTerritory.retrySameRequest
          ? t('game:territory_ranked_retry', '请求未返回结果。重试沿用同一次请求，请以服务端剩余次数为准。')
          : t('game:territory_quota_error', '暂时无法查询领地额度，可以重试，对局仍可继续。')}
        onRetry={() => { void rankedTerritory.activate(); }} onClose={rankedTerritory.dismiss}
      />
      <TerritoryDialog
        source="star" open={engineMode && !isGameOver && !!engineTerritory?.visible && !showExitConfirm && !showResignConfirm && !sessionGone} phase={engineTerritory?.phase ?? 'idle'}
        lead={engineTerritory?.result?.delta} winrate={engineTerritory?.result?.winrate}
        quotaNote={t('game:territory_star_quota', '星阵账号领地道具剩余 {n} 次 · 同局面可免费复看').replace('{n}', String(engineItemCounts?.area ?? '—'))}
        error={t('game:territory_star_error', '请求未返回结果，请以星阵账号实际道具数为准。重新查询可能使用道具。')}
        onRetry={() => { void handleEngineAnalysis('area', true); }} onClose={dismissEngineTerritory}
      />

      {/* State C: 终局数子 — territory coloring is forced via boardAnalysisToggles above.
          留在棋盘 ONLY flips EndgameCard's own local `dismissed` state to hide the card — the
          game stays ended (useGameSession's handleAction has no 'resume' branch; calling it
          would be a silent no-op). 确认终局 (handleExit) navigates out. `key={sessionId}`
          remounts EndgameCard fresh (dismissed=false) whenever a new session/game loads.
          DESCOPED: dead-stone dimming + red-X needs a backend dead_stones field + a
          kiosk-only overlay (Gate S) — not shipped in this cut; Board.tsx is untouched.

          `!timeoutLoserColor`:超时判负那一态已经在右栏状态条里说完了(设计稿 05b 就是
          只有状态条、没有这张居中卡),两处同时出现会是两个「复盘本局」键叠在一起。 */}
      {isGameOver && !timeoutLoserColor && (
        <EndgameCard
          celebrating={celebrating}
          key={sessionId}
          gameState={gameState}
          t={t}
          onExit={handleExit}
          onReview={handleReview}
        />
      )}

      <Dialog
        open={ogsNoDeadConfirm === ogsScoringScope && onlinePhase === 'scoring' && !showExitConfirm && !showResignConfirm && !sessionGone}
        onClose={() => setOgsNoDeadConfirm(null)}
        className="kiosk-game-side-dialog"
      >
        <DialogTitle>{t('game:ogs_no_dead_confirm_title', '确认无死子')}</DialogTitle>
        <DialogContent>
          <DialogContentText>
            {t('game:ogs_no_dead_confirm_body', '盒子尚未同步 OGS 死子标记；确认会向 OGS 发送无死子。若有待提子的棋，请点继续下棋')}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setOgsNoDeadConfirm(null)}>{t('game:ogs_no_dead_cancel', '取消无死子确认')}</Button>
          <Button
            disabled={onlineScoringPending}
            onClick={() => {
              setOgsNoDeadConfirm(null);
              void sendOgsScoring('accept');
            }}
          >
            {t('game:ogs_no_dead_send', '确认发送无死子')}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog open={!!opponentCountRequest && !showExitConfirm && !showResignConfirm && !sessionGone} className="kiosk-game-side-dialog">
        <DialogTitle>{t('game:opponent_count_title', '对方请求数子')}</DialogTitle>
        <DialogContent>
          <DialogContentText>{t('game:opponent_count_body', '{name}请求结束对局并数子，是否同意？').replace('{name}', () => opponentCountRequest?.requester_name ?? '')}</DialogContentText>
          {countNotice === '回应数子请求失败，请重试' && <Alert severity="error">{countNoticeText}</Alert>}
        </DialogContent>
        <DialogActions>
          <Button color="inherit" onClick={handleExit}>{t('game:exit_game', '退出对局')}</Button>
          <Button disabled={countResponding} onClick={() => void respondToLobbyCount(false)}>{t('game:count_decline', '拒绝数子')}</Button>
          <Button disabled={countResponding} variant="contained" onClick={() => void respondToLobbyCount(true)}>{t('game:count_accept', '接受数子')}</Button>
        </DialogActions>
      </Dialog>

      {/* Resign confirmation (state D) */}
      {localGame ? (
        /* 本地对局:两个人都在屏前,「认输」不能默认判轮到走的那一方(P5)—— 先问谁认输。 */
        <Dialog open={showResignConfirm && !showExitConfirm && !sessionGone} onClose={() => { setShowResignConfirm(false); setResignError(null); }} className="kiosk-game-side-dialog">
          <DialogTitle sx={{ color: 'text.primary' }}>{t('game:which_side_resigns', '哪一方认输？')}</DialogTitle>
          <DialogContent>
            <Typography>{t('game:resign_local_body', '对方记中盘胜，这局会存进历史对局。')}</Typography>
            {resignError && <Alert severity="error" sx={{ mt: 1.5 }}>{resignError}</Alert>}
          </DialogContent>
          <DialogActions disableSpacing sx={{ flexDirection: 'column', alignItems: 'stretch', gap: 1 }}>
            <Box sx={{ display: 'flex', gap: 1 }}>
              <Button variant="contained" color="error" sx={{ flex: 1 }} disabled={resigningConfirm} startIcon={<span className="disc b" />} onClick={() => { void handleLocalResign('B'); }}>
                {t('game:black_resigns', '黑方认输')}
              </Button>
              <Button variant="contained" color="error" sx={{ flex: 1 }} disabled={resigningConfirm} startIcon={<span className="disc w" />} onClick={() => { void handleLocalResign('W'); }}>
                {t('game:white_resigns', '白方认输')}
              </Button>
            </Box>
            <Button variant="outlined" fullWidth onClick={() => { setShowResignConfirm(false); setResignError(null); }}>{t('Cancel', '取消')}</Button>
            <Button variant="outlined" fullWidth onClick={() => {
              setShowResignConfirm(false);
              setResignError(null);
              navigate('/kiosk/play');
            }}>
              {t('game:leave_keep_game', '先离开，不认输')}
            </Button>
          </DialogActions>
        </Dialog>
      ) : (
        <Dialog open={showResignConfirm && !showExitConfirm && !sessionGone} onClose={() => { setShowResignConfirm(false); setResignError(null); }} className="kiosk-game-side-dialog">
          <DialogTitle sx={{ color: 'text.primary' }}>{resignTitle}</DialogTitle>
          {resignError && <DialogContent><Alert severity="error">{resignError}</Alert></DialogContent>}
          <DialogActions>
            <Button onClick={() => { setShowResignConfirm(false); setResignError(null); }}>{t('Cancel', '取消')}</Button>
            <Button onClick={() => {
              setShowResignConfirm(false);
              setResignError(null);
              navigate(onlineGame ? onlineHome : '/kiosk/play');
            }}>
              {t('game:leave_keep_game', '先离开，不认输')}
            </Button>
            <Button
              color="error"
              disabled={resigningConfirm || (onlineGame && (!myColor || onlinePhase === 'finished'))}
              onClick={async () => {
                if (resigningConfirm) return;
                setResigningConfirm(true);
                setResignError(null);
                try {
                  await session.handleAction('resign');
                  setShowResignConfirm(false);
                } catch (error) {
                  setResignError(requestFailureKind(error));
                  return;
                } finally {
                  setResigningConfirm(false);
                }
                // Finding 2 (HIGH): a CONFIRMED resign always ends the game — whether or
                // not it was reached via EngineMoveErrorDialog's 认输 button — so the
                // physical engine-error recovery dialog (if open) is now irrelevant.
                // No-op if it was never open (clearPhysicalEngineError just sets null->null).
                session.clearPhysicalEngineError();
              }}
            >
              {t('Resign', '认输')}
            </Button>
          </DialogActions>
        </Dialog>
      )}

      {/* Exit confirmation */}
      {localGame ? (
        /* 本地对局退出 = 删会话、不存谱(v2 D2)。已终局不会走到这里(handleExit 直接离开)。 */
        <Dialog open={showExitConfirm && !sessionGone} onClose={() => setShowExitConfirm(false)} className="kiosk-game-side-dialog">
          <DialogTitle>{t('game:exit_confirm_title', '退出这局？')}</DialogTitle>
          <DialogContent><Typography>{t('game:exit_unsaved_body', '这局还没下完，退出后不会保存。')}</Typography></DialogContent>
          <DialogActions sx={{ display: 'flex', gap: 1 }}>
            <Button variant="outlined" sx={{ flex: 1, whiteSpace: 'nowrap' }} onClick={() => setShowExitConfirm(false)}>{t('game:keep_playing', '继续下')}</Button>
            <Button variant="outlined" color="error" sx={{ flex: 1, whiteSpace: 'nowrap' }} onClick={handleExitWithoutSaving}>
              {t('game:exit_unsaved', '退出不保存')}
            </Button>
          </DialogActions>
        </Dialog>
      ) : (
        <Dialog open={showExitConfirm && !sessionGone} onClose={() => { setShowExitConfirm(false); setResignError(null); }} className="kiosk-game-side-dialog">
          <DialogTitle>{exitResignTitle}</DialogTitle>
          {resignError && <DialogContent><Alert severity="error">{resignError}</Alert></DialogContent>}
          <DialogActions>
            <Button onClick={() => { setShowExitConfirm(false); setResignError(null); }}>{t('Cancel', '取消')}</Button>
            <Button data-testid="exit-leave-keep" onClick={() => {
              setShowExitConfirm(false);
              setResignError(null);
              navigate(onlineGame ? onlineHome : '/kiosk/play');
            }}>
              {t('game:leave_keep_game', '先离开，不认输')}
            </Button>
            <Button
              color="error"
              disabled={resigningExit || (onlineGame && (!myColor || onlinePhase === 'finished'))}
              onClick={async () => {
                if (resigningExit) return;
                setResigningExit(true);
                setResignError(null);
                try {
                  await session.handleAction('resign');
                } catch (error) {
                  setResignError(requestFailureKind(error));
                  return;
                } finally {
                  setResigningExit(false);
                }
                // Same as the resign-confirm dialog above: this is another path that
                // confirms a resign, so the engine-error recovery dialog (if open) must
                // close too — no-op if it wasn't open.
                session.clearPhysicalEngineError();
                navigate(onlineGame ? onlineHome : '/kiosk/play');
              }}
            >
              {t('resign_and_exit', '认输并退出')}
            </Button>
          </DialogActions>
        </Dialog>
      )}

      {/* 这局在服务端已经没了。说人话 + 给出口。说的是「本机没有这一局了」,不是「你认输了」:
          回收会话不会结束远端对局(真正的远端认输在 gateway.py:399-420)。 */}
      <Dialog open={sessionGone && !gameGoneAcknowledged} className="kiosk-game-side-dialog"
              onClose={() => { setGameGoneAcknowledged(true); navigate(onlineGame ? onlineHome : '/kiosk/play'); }}>
        <DialogTitle sx={{ color: 'text.primary' }}>{t('game:unavailable_title', '这一局已经打不开了')}</DialogTitle>
        <DialogContent>
          {/* 这里**不能**复用载入失败那一屏的 `game:unavailable_reason` —— 它第三条说
              「或者它属于另一个账号」,而那种局根本产不出 `gone` 这个信号:别人的会话是
              403 / `1008 "Session unavailable"`,落的是 `rejected`。只说能产出它的那两种。 */}
          <Typography>{t('game:gone_reason', '可能是盒子重启过，或者这一局闲置太久被清理了。')}</Typography>
        </DialogContent>
        <DialogActions>
          <Button data-testid="game-gone-leave"
                  onClick={() => { setGameGoneAcknowledged(true); navigate(onlineGame ? onlineHome : '/kiosk/play'); }}>
            {t('game:back_to_play', '回到对弈')}
          </Button>
        </DialogActions>
      </Dialog>

      {/* 星阵道具次数不足 (7003) — 本终端不代充，引导去星阵充值 */}
      <Dialog open={insufficientKind !== null && !showExitConfirm && !showResignConfirm && !sessionGone} onClose={() => setInsufficientKind(null)} className="kiosk-game-side-dialog">
        <DialogTitle>
          {insufficientKind && t('{item} exhausted', '{item}道具已用尽').replace('{item}', ENGINE_KIND_LABEL[insufficientKind])}
        </DialogTitle>
        <DialogContent>
          <DialogContentText>
            {insufficientKind && t(
              '{item} quota is insufficient — please recharge in the Golaxy app; this terminal cannot recharge for you.',
              '{item}次数不足 · 请在星阵 App 充值 · 本终端不代充'
            ).replace('{item}', ENGINE_KIND_LABEL[insufficientKind])}
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setInsufficientKind(null)}>{t('Close', '关闭')}</Button>
        </DialogActions>
      </Dialog>

      <Dialog open={!!judgeUndecided && judgeUndecided.positionKey === enginePositionKey && !isGameOver && !showExitConfirm && !showResignConfirm && !sessionGone}
        className="kiosk-game-side-dialog" data-testid="golaxy-judge-undecided">
        <DialogTitle>{t('game:golaxy_undecided_title', '还有归属未定的位置')}</DialogTitle>
        <DialogContent>
          <Typography variant="body2">{t('game:golaxy_undecided_body', '星阵尚未给出胜负裁定，这局继续进行。')}</Typography>
          {judgeUndecided && judgeUndecided.points.length > 0 && (
            <Typography sx={{ mt: 1.5, color: '#f3d6ff', fontWeight: 700, fontSize: 22, overflowWrap: 'anywhere' }}>
              {judgeUndecided.points.map(({ row, col }) => formatGtpCoord(col, boardSize - 1 - row, boardSize)).join('、')}
            </Typography>
          )}
          <Typography variant="caption" sx={{ display: 'block', mt: 1 }}>
            {t('game:golaxy_undecided_led', '紫圈标出电子棋盘位置，实体棋盘对应位置闪紫灯。')}
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button variant="contained" onClick={() => { stopJudgeVoice(); setJudgeUndecided(null); setEngineOverlay(null); setActiveEngineKind(null); }}>
            {t('game:keep_playing', '继续对局')}
          </Button>
        </DialogActions>
      </Dialog>

      {/* Vision sync overlay — suppressBoardLost consolidates the board-loss surfaces
          (see the precedence comment above recalOpen): its own board_lost modal is
          suppressed whenever the escalation dialog OR the recalibration modal is up. */}
      {/* 终局后卸载识别恢复界面；本地确认布局由其专属流程管理。 */}
      {physicalPlay && !isGameOver && !localConfirmationLayout && (
        <VisionSyncOverlay
          syncEvents={visionSync.syncEvents}
          onExit={handleExit}
          exitConfirmationOpen={showExitConfirm || showResignConfirm || sessionGone}
          sessionId={sessionId ?? null}
          gameId={session.gameState?.game_id ?? null}
          onRefreshState={session.refreshStateForRecovery}
          onStateUpdate={session.setGameState}
          boardSize={session.gameState?.board_size?.[0] ?? 19}
          playerToMove={humanColor && gameState.player_to_move !== humanColor ? null : gameState.player_to_move}
          currentNodeId={session.gameState?.current_node_id ?? null}
          platformPendingStone={engineMode && session.platformPendingMove ? {
            row: boardSize - 1 - session.platformPendingMove.row,
            col: session.platformPendingMove.col,
            color: gameState.player_to_move === 'B' ? 1 : 2,
          } : null}
          suppressBoardLost={escalationOpen || recalOpen}
          onAttentionChange={setVisionAttentionPoints}
        />
      )}

      {/* AI hint panel + error */}
      <ConsumptionQuoteDialog
        kiosk
        quote={sessionIsGameOver || showExitConfirm || showResignConfirm || sessionGone ? null : paid.pendingQuote}
        busy={paid.busy}
        error={paid.error}
        onConfirm={() => void paid.confirm()}
        onCancel={paid.cancel}
        onExit={handleExit}
      />
      <Snackbar className="kiosk-game-toast" open={!!paid.error && !paid.pendingQuote} anchorOrigin={{ vertical: 'top', horizontal: 'center' }} message={paid.error} />
      <Snackbar className="kiosk-game-toast" open={!!hintError} autoHideDuration={5000} onClose={() => setHintError(null)}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }} message={hintError} />

      {/* Camera disconnect toast */}
      <Snackbar className="kiosk-game-toast" open={physicalPlay && !isGameOver && cameraDisconnectToast} autoHideDuration={5000} onClose={() => setCameraDisconnectToast(false)}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}>
        <Alert severity="warning" onClose={() => setCameraDisconnectToast(false)}>
          {t('Camera disconnected, switched to touch mode', '摄像头断开，已切换为触屏模式')}
        </Alert>
      </Snackbar>

      {/* Physical catch-up reminder toast */}
      <Snackbar
        className="kiosk-game-toast"
        open={physicalPlay && !isGameOver && reminderOpen}
        autoHideDuration={8000}
        onClose={() => setReminderOpen(false)}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}
        message={t('Please place the AI stone at the lit point first', '请先将 AI 棋子摆到棋盘亮灯处')}
      />

      {/* Physical desync escape hatch */}
      <PhysicalSyncEscalationDialog
        open={physicalPlay && !isGameOver && escalationOpen && !showExitConfirm && !showResignConfirm && !sessionGone}
        toPlace={session.physicalReminder?.to_place ?? []}
        toRemove={session.physicalReminder?.to_remove ?? []}
        onClose={() => setEscalationOpen(false)}
        onScreenPlay={fallBackToScreen}
        onExit={handleExit}
      />

      {/* Physical engine-move (Golaxy 隧道) bounded-retry failure — physical mode only;
          pure-screen engine games keep the existing engineErrorToast path (handleBoardMove)
          untouched. Gate the ERROR PROP (not the mount) on physicalPlay so the dialog
          component itself stays mounted across any physicalPlay flap without losing its
          local dismissed-token bookkeeping (mirrors PhysicalSyncEscalationDialog's always-
          mounted pattern). */}
      <EngineMoveErrorDialog
        error={physicalPlay && !isGameOver ? session.physicalEngineError : null}
        sessionId={sessionId ?? null}
        token={token ?? undefined}
        boardSize={gameState.board_size[0]}
        reminderTick={session.awaitingRemovalReminder}
        onDismiss={session.clearPhysicalEngineError}
        onResign={() => { setResignError(null); setShowResignConfirm(true); }}
        onExit={handleExit}
        suppressed={showExitConfirm || showResignConfirm || sessionGone}
      />

      {/* 数子在途 —— 服务端可能正在给这一手补分析,这几秒里屏上不能什么都不说 */}
      <Snackbar className="kiosk-game-toast" open={counting} anchorOrigin={{ vertical: 'top', horizontal: 'center' }}>
        <Alert severity="info">{t('game:counting', '正在数子…')}</Alert>
      </Snackbar>

      {/* Count (数子) error toast */}
      <Snackbar className="kiosk-game-toast" open={!!countError} autoHideDuration={5000} onClose={() => setCountError(null)}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}>
        <Alert severity="warning" onClose={() => setCountError(null)}>{countErrorText}</Alert>
      </Snackbar>
      <Snackbar open={!!timeoutError && timeoutError.scope === timeoutScope}
        className="kiosk-game-toast"
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }} onClose={() => setTimeoutError(null)}>
        <Alert severity="error" onClose={() => setTimeoutError(null)}>{timeoutError?.reason === 'not_delivered'
          ? t('game:timeout_not_delivered', '超时判定没有送达，请检查连接后重新进入这一局')
          : timeoutError ? failureLine(t('game:timeout_failed', '超时判定没有完成'), timeoutError.reason, t) : null}</Alert>
      </Snackbar>
      <Snackbar className="kiosk-game-toast" open={!!resignError && !showExitConfirm && !showResignConfirm} autoHideDuration={5000} onClose={() => setResignError(null)}>
        <Alert severity="error" onClose={() => setResignError(null)}>{resignError}</Alert>
      </Snackbar>

      {/* Review (复盘) save-SGF failure toast */}
      <Snackbar className="kiosk-game-toast" open={reviewError} autoHideDuration={5000} onClose={() => setReviewError(false)}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}>
        <Alert severity="error" onClose={() => setReviewError(false)}>
          {t('Could not open review, please retry', '无法进入复盘，请重试')}
        </Alert>
      </Snackbar>

      {/* 星阵掉线 —— **这一屏唯一说得出「连不上了」的地方**(平台条那三个值一个都喂不了,
          见 scope.md 屏 10),所以它**不自动消失**:`autoHideDuration={null}`。
          兄弟几条 toast 照旧 5–8 秒自己走,它们说的是「这一次操作失败了,再试一次」;
          这一条说的是「对面没了,你现在要么重试落子、要么退出弃局」——
          6 秒之后屏上什么都不剩,而那盘棋还卡在那儿,用户不知道自己在等什么。
          `<Alert onClose>` 那颗 × 是唯一的关法,右上角,手指够得到。 */}
      <Snackbar className="kiosk-game-toast" open={engineErrorToast} autoHideDuration={null} onClose={() => setEngineErrorToast(false)}
        anchorOrigin={{ vertical: 'top', horizontal: 'center' }}>
        <Alert severity="error" onClose={() => setEngineErrorToast(false)}>
          {t('AI connection error — please retry your move, or exit to abandon the game.', 'AI 连接出错，请重试落子，或退出以放弃对局。')}
        </Alert>
      </Snackbar>
    </Box>
  );
};

export default GamePage;
