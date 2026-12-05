import type {
  AiLadderCountingReason,
  AiLadderGameLifecycle,
  AiLadderReadyStatus,
  AiLadderSettlementReceipt,
  AiLadderSettlementSync,
  AiLadderStartPreferences,
  AiLadderStartResponse,
} from './types';
import { authHeaders as localAuthHeaders } from '../../api';
import { apiFetch } from '../../utils/apiBase';

export class AiLadderApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'AiLadderApiError';
    this.status = status;
  }
}

const authHeaders = (token?: string): Record<string, string> =>
  token ? { Authorization: `Bearer ${token}` } : {};

const aiLadderCountingReasons: readonly AiLadderCountingReason[] = [
  'invalid_game_type',
  'engine_unavailable',
  'inconclusive',
  'opponent_not_eligible',
  'opponent_rung_mismatch',
];

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null;

const isGameLifecycle = (
  value: unknown,
  gameId: string,
): value is AiLadderGameLifecycle => {
  if (!isRecord(value) || value.game_id !== gameId) {
    return false;
  }
  if (value.state === 'active' || value.state === 'pending_settlement') return true;
  // `released` = 让掉一个从没开始的预约。它**没有 receipt**,所以必须在下面那道
  // 「没有 receipt 就不认」的检查之前放行;顺手把 counted 钉死,免得哪天后端在这条路上
  // 记了账还能悄悄通过。
  if (value.state === 'released') return value.counted === false;
  if (value.state !== 'settled' || !isRecord(value.receipt)) return false;
  const { counted, reason } = value.receipt;
  return typeof counted === 'boolean'
    && (reason === null
      || (typeof reason === 'string' && aiLadderCountingReasons.includes(reason as AiLadderCountingReason)));
};

const createApiError = async (response: Response): Promise<AiLadderApiError> => {
  let detail = `Request failed ${response.status}`;
  try {
    const body = await response.json() as { detail?: unknown };
    if (typeof body.detail === 'string') detail = body.detail;
  } catch {
    // Keep the status-based fallback for non-JSON gateway errors.
  }
  return new AiLadderApiError(response.status, detail);
};

const parseResponse = async <T,>(response: Response): Promise<T> => {
  if (response.ok) return response.json() as Promise<T>;
  throw await createApiError(response);
};

export interface AiLadderTerritoryQuota { remaining: number; in_flight: boolean }
export interface AiLadderTerritoryResult {
  remaining: number;
  move_count: number;
  ownership: number[];
  black_area: number;
  white_area: number;
  /** Optional black-perspective estimate; older successful receipts omit it. */
  score_lead?: number | null;
  stale?: boolean;
}

export const getAiLadderTerritoryQuota = async (
  sessionId: string,
  signal?: AbortSignal,
): Promise<AiLadderTerritoryQuota> => parseResponse(await apiFetch(
  `/api/ai-ladder/territory?session_id=${encodeURIComponent(sessionId)}`,
  { headers: localAuthHeaders(), credentials: 'same-origin', signal },
));

export const requestAiLadderTerritory = async (
  sessionId: string,
  requestId: string,
): Promise<AiLadderTerritoryResult> => parseResponse(await apiFetch('/api/ai-ladder/territory', {
  method: 'POST',
  headers: { 'Content-Type': 'application/json', ...localAuthHeaders() },
  credentials: 'same-origin',
  body: JSON.stringify({ session_id: sessionId, request_id: requestId }),
}));

const parseGameLifecycleResponse = async (
  response: Response,
  gameId: string,
  allowActive = false,
): Promise<AiLadderGameLifecycle> => {
  if (response.ok || response.status === 409) {
    try {
      const lifecycle: unknown = await response.clone().json();
      if (isGameLifecycle(lifecycle, gameId) && (allowActive || lifecycle.state !== 'active')) return lifecycle;
    } catch {
      // Invalid lifecycle responses use the same API error mapping as other failures.
    }
  }
  throw await createApiError(response);
};

export const getAiLadderGameStatus = async (
  gameId: string,
  token?: string,
  signal?: AbortSignal,
): Promise<AiLadderGameLifecycle> => parseGameLifecycleResponse(await apiFetch(
  `/api/v1/ai-ladder/games/${encodeURIComponent(gameId)}/status`,
  { headers: authHeaders(token), credentials: 'same-origin', signal },
), gameId, true);

export const getAiLadderStatus = async (token?: string, signal?: AbortSignal): Promise<AiLadderReadyStatus> =>
  parseResponse(await apiFetch('/api/v1/ai-ladder/status', {
    headers: authHeaders(token),
    credentials: 'same-origin',
    signal,
  }));

export const getAiLadderSettlementReceipt = async (
  gameId: string,
  token?: string,
  signal?: AbortSignal,
): Promise<AiLadderSettlementReceipt> =>
  parseResponse(await apiFetch(`/api/v1/ai-ladder/settlements/${encodeURIComponent(gameId)}`, {
    headers: authHeaders(token),
    credentials: 'same-origin',
    signal,
  }));

export const startAiLadderGame = async (
  preferences: AiLadderStartPreferences,
  token?: string,
): Promise<AiLadderStartResponse> =>
  parseResponse(await apiFetch('/api/v1/ai-ladder/start', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    credentials: 'same-origin',
    body: JSON.stringify(preferences),
  }));

/**
 * 立刻再送一次这一局的成绩,不等退避走完。
 *
 * 返回的是**这一次尝试之后**的 outbox 状态,所以按钮自己的响应就是刷新 —— 不需要
 * 再去查一次 `/status` 才知道按下去发生了什么。这条路只有盒子有(云端没有 outbox),
 * 网页直连时会 404,调用方据此不显示这个按钮。
 */
export const retryAiLadderSettlement = async (
  gameId: string,
  token?: string,
): Promise<{ game_id: string; sync: AiLadderSettlementSync | null }> =>
  parseResponse(await apiFetch(`/api/v1/ai-ladder/games/${encodeURIComponent(gameId)}/settlement/retry`, {
    method: 'POST',
    headers: authHeaders(token),
    credentials: 'same-origin',
  }));

export const endAiLadderGame = async (
  gameId: string,
  token?: string,
): Promise<AiLadderGameLifecycle> => {
  const response = await apiFetch(`/api/v1/ai-ladder/games/${encodeURIComponent(gameId)}/end`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders(token) },
    credentials: 'same-origin',
    body: JSON.stringify({ reason: 'user_resigned' }),
  });
  return parseGameLifecycleResponse(response, gameId);
};
