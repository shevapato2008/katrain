import { apiFetch } from './utils/apiBase';
import { getCompanionWriteHeaders, notifySeqConflict } from './companion/companionSync';

/** An absent or invalid membership count is unknown, never an estimate from sockets. */
export function verifiedSpectatorCount(value: unknown): number | undefined {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : undefined;
}

export interface PlayerInfo {
  player_type: string;
  player_subtype: string;
  name: string;
  user_id?: number | string | null;
  public_username?: string | null;
  calculated_rank: string | null;  // pre-existing quirk: typed string|null though backend emits int|None; NOT changed here
  rank_display?: string | null;    // NEW: ladder 段位 (optional to avoid breaking existing PlayerInfo literals)
  periods_used: number;
  main_time_used: number;
}

export type GameType = 'free' | 'ranked' | 'rated' | 'ai_ladder_ranked' | 'pvp_local' | 'pvp_online' | 'pvp_lobby';

export interface LobbyTerritoryResult {
  session_id: string;
  game_id: string;
  current_node_id: number;
  move_count: number;
  board_size: [number, number];
  ownership: number[];
  black_area: number;
  white_area: number;
  stale: boolean;
}

export interface LocalConfirmationState {
  enabled: boolean;
  status: 'idle' | 'recognizing';
  reason?: 'no_stone' | 'multiple_stones' | 'capture_remaining' | 'timeout' | 'illegal_move' | 'unavailable'
    | 'frame_overexposed' | 'frame_underexposed' | null;
  points?: { row: number; col: number }[];
}

export interface LocalConfirmRequest {
  session_id: string;
  expected_game_id: string;
  expected_node_id: number;
  color: 'B' | 'W';
  request_id: string;
  input: 'screen' | 'physical';
  action: 'move' | 'pass';
  coords: [number, number] | null;
}

export interface GameState {
  game_id: string;
  seq?: number;
  origin_client_id?: string | null;
  /** Opaque full-path fingerprint captured in the same frame as this board. */
  expected_position_key?: string | null;
  board_size: [number, number];
  komi: number;
  handicap: number;
  ruleset: string;
  current_node_id: number;
  current_node_index: number;
  /**
   * 主线着法(从根到当前,再顺着首子往下),**含根节点** —— 所以 `history[0]` 的
   * `move`/`player` 是 `null`,第 n 手在 `history[n]`。
   *
   * `move` / `player` 是着法本身,不是分析结果:`score`/`winrate` 没算出来时是 `null`,
   * 而这两个照旧有值(`interface.py` 那个循环里 `node.move` 直接就在手边)。
   * `move` 的口径是 `Move.gtp()`:普通着法 `"Q16"`、虚手 `"pass"`、根节点 `null`。
   *
   * ⚠️ 拼棋谱**只能用它**:`stones` 虽然带 `move_number`,却**不含被提掉的子** ——
   * 拿 `stones` 拼出来的棋谱会缺手。
   */
  history: {
    node_id: number;
    score: number | null;
    winrate: number | null;
    move?: string | null;
    player?: 'B' | 'W' | null;
  }[];
  player_to_move: string;
  stones: [string, [number, number] | null, number | null, number | null][];
  last_move: [number, number] | null;
  prisoner_count: { B: number; W: number };
  analysis: any;
  commentary: string;
  is_root: boolean;
  is_pass: boolean;
  end_result: string | null;
  /** 对局级终局事实；游标退回后仍保留。旧服务端可不带。 */
  terminal_result?: string | null;
  children: [string, [number, number] | null][];
  ghost_stones: [string, [number, number] | null][];
  players_info: { B: PlayerInfo; W: PlayerInfo };
  note: string;
  ui_state: {
    show_children: boolean;
    show_dots: boolean;
    show_hints: boolean;
    show_policy: boolean;
    show_ownership: boolean;
    show_move_numbers: boolean;
    show_coordinates: boolean;
    zen_mode: boolean;
  };
  sockets_count?: number;
  /** Unique authenticated viewers excluding both player seats; absent on older servers. */
  spectator_count?: number;
  timer?: {
    paused: boolean;
    main_time_used: number;
    current_node_time_used: number;
    next_player_periods_used: number;
    /** 这一局的时限是开局设置写的(服务端 `timer_configured`)。星阵 / 大厅局没有,别把它们当计时局。 */
    configured?: boolean;

    settings: {
      main_time: number;
      byo_length: number;
      byo_periods: number;
      minimal_use: number;
      sound: boolean;
    };
  };
  language: string;
  count_min_moves?: number;
  /**
   * 双方各停一手、这一局还没有正式胜负时，允许 `/api/count/request` 跳过手数门槛。
   * 本地局由客户端自动请求；大厅局由中央自动补分，失败时结合 `degraded` 开放重试。
   */
  awaiting_count?: boolean;
  /** 大厅局双 pass 后中央自动补分失败；此时可手动重试数子。 */
  degraded?: boolean;
  engine?: "local" | "cloud";
  trainer_settings?: {
    eval_thresholds: number[];
    show_dots: boolean[];
    save_feedback: boolean[];
    save_marks: boolean[];
    eval_show_ai: boolean;
    lock_ai: boolean;
    top_moves_show: string;
    max_top_moves_on_board: number;
    low_visits: number;
    fast_visits?: number;
    max_visits?: number;
  };
  game_type?: GameType;
  local_confirmation?: LocalConfirmationState;
  analysis_allowed?: boolean;
  /**
   * Whether shared state delivers analysis. False also covers membership mode,
   * where an eligible authenticated player obtains a private paid receipt.
   * This flag alone does not establish login or session participation.
   */
  analysis_delivered?: boolean;
  // True once an ai:ladder player refused to move because the engine cannot serve the
  // seated rung at its calibrated strength (interface._surface_ladder_unavailable).
  // It is a terminal condition for the current turn, not a transient one: nothing will
  // arrive later, so the UI must stop saying "AI 思考中…" and say what happened.
  // Cleared by the next successful AI move and by every new game.
  last_ladder_error?: boolean;
  // "B" | "W" = the color the REMOTE ENGINE plays in an engine-play game (Golaxy
  // 人机对弈 genmove tunnel); null/absent for every other game shape (local HvAI,
  // PVP, multiplayer). Authoritative signal for humanColor/aiColor derivation —
  // see kiosk/pages/GamePage.tsx deriveHumanColor/deriveAiTurnState (G2).
  platform_engine_color?: 'B' | 'W' | null;
  /** Verified platform seats; an empty map does not imply platform mode. */
  platform_player_ranks?: Partial<Record<'B' | 'W', string | null>>;
  /** Actual account owning the sole human seat in this eligible private AI game. */
  rank_owner?: { user_id: number; color: 'B' | 'W' } | null;
  /** OGS online game: the authenticated box user's seat, supplied by the session bridge. */
  platform_my_color?: 'B' | 'W' | null;
  /** Self-owned PvP mirror also exposes this neutral seat alias. */
  my_color?: 'B' | 'W' | null;
  /** Current OGS phase, mirrored in get_state so reload can restore scoring UI. */
  platform_phase?: 'playing' | 'paused' | 'scoring' | 'finished' | null;
}

export interface SessionResponse {
  session_id: string;
  state: GameState;
}

/** 会话已经不在这台机器上了(闲置回收 / 重启 / 被删)。服务端 `_session_gone_reply`
    (`katrain/web/server.py`)只有 `/api/resign` 和 `/api/timeout` 会回这个形状。
    它**不带** `state`,也**不表示远端对局结束** —— 真正的远端认输在 gateway.py:399-420。*/
export interface SessionGoneResponse {
  session_id: string;
  status: 'session_gone';
}

/** 这两个端点要么回常规回执(含 OGS 异步 `status: "pending"`),要么回「这局没了」。
    写成联合类型是为了让 `tsc -b` 在每个读 `.state` 的调用点上强制先收窄。 */
export type EndGameResponse = (SessionResponse & { status?: 'pending' | 'ok' }) | SessionGoneResponse;

export function isSessionGoneResponse<T extends object>(
  res: T | SessionGoneResponse | null | undefined,
): res is SessionGoneResponse {
  return !!res && typeof res === 'object' && 'status' in res && (res as { status?: unknown }).status === 'session_gone';
}

// --- Cross-platform play types ---

export interface PlatformInfo {
  platform: string;
  connected: boolean;
  supports_live_play: boolean;
  supports_automatch: boolean;
  supports_rooms: boolean;
  supports_seek_graph: boolean;
  supports_engine_play: boolean;
  saved_username?: string;
}

export interface EngineLevel {
  elo_score: number;
  level_name: string;   // e.g. "1级"
  name: string;         // bot name e.g. "星铠虾"
  goal_difference: number;
  timing: string;
  display_elo: number;
  ref_rank: string;
}

// One rung of the local 棋力阶梯 (strength-ladder) 41-rung opponent — the UI-facing
// subset served by GET /api/ladder-rungs (see katrain/web/server.py). 星阵-free.
// That route and /api/v1/ai-ladder/catalog both return catalog_projection(), so the
// casual picker and the ranked catalog can never disagree about names or count.
export interface LadderRung {
  rung: number;
  rank_name: string;
  // 服务端目录投影的全部字段（`ai_ladder_catalog.catalog_projection`）。原来这里只有前两个，
  // 于是任何按认证/可用性过滤的代码都读不到字段 —— 而本仓 `tsc --noEmit` 检查 0 个文件
  // （根 tsconfig 是 `files: []` + references），漏了也不会红，要用 `tsc -b`。
  certification_status: 'certified' | 'provisional';
  // `unavailable` = 坐不上去。今天它恰好等于「已封档」(`ladder._RETIRED_RUNGS`)，
  // 因为认证集与可坐集重合；但判据是这个字段本身，不是封档清单的前端副本。
  availability: 'available' | 'unavailable';
  route: string;
}

export interface PlatformStatusResponse {
  platforms: PlatformInfo[];
}

export interface EngineHealthResponse {
  status: string;
  katago_model?: string | null;
  /** 产品版本(`katrain/core/constants.py` 的 `VERSION`)。老服务端不回它 ⇒ 可选;拿不到就不画,不写「未知」。 */
  version?: string;
  engines: {
    local: string;
    cloud: string;
  };
}

// --- Engine analysis (area/options/judge/variation) ---
// Shapes are `dataclasses.asdict` of the GolaxyAdapter.engine_analysis results
// (katrain/web/platforms/golaxy/adapter.py: AreaAnalysis/OptionsAnalysis/
// VariationAnalysis/JudgeAnalysis).

export interface OwnershipPoint {
  col: number;
  row: number;
  value: number;
}
export interface JudgePoint {
  col: number;
  row: number;
  owner: string; // "U" | "B" | "W"
}
export interface AnalysisCandidate {
  col: number;
  row: number;
  prob: number;
  winrate: number;
  delta: number;
  missing_metrics?: Array<'prob' | 'winrate' | 'delta'> | null;
}
export interface AnalysisPoint {
  col: number;
  row: number;
}
export type EngineAnalysisData =
  | { ownership: OwnershipPoint[]; winrate: number; delta: number } // area
  | { candidates: AnalysisCandidate[] } // options
  | { sequence: AnalysisPoint[]; winrate: number; delta: number } // variation
  | { ownership: JudgePoint[]; winner: string; delta: number }; // judge
export type EngineAnalysisResponse =
  | { ok: true; kind: "area" | "options" | "judge" | "variation"; data: EngineAnalysisData; ended?: boolean; state?: GameState; physical_lamps?: boolean }
  | { ok: false; reason: "insufficient"; kind: string };
// Remaining metered-道具 counts for the analysis-button badges. Each is a
// number, or null when the platform didn't report it (render as "unknown",
// never as 0). judge (形势) is free and has no count.
export interface EngineItemCounts {
  area: number | null;
  options: number | null;
  variation: number | null;
}

export interface PlatformUser {
  user_id: string;
  username: string;
  rank: string;
  status: string;
}

/** Display projection for the Golaxy lobby; unknown upstream fields stay null. */
export interface GolaxyOnlinePlayer {
  user_id: string;
  username: string;
  rank: string | null;
  status: string | null;
  // Verified display projections; malformed or missing values remain null.
  wins?: number | null;
  losses?: number | null;
  is_self?: boolean; // Compared with the caller usercode verified by check_token.
  invite_able?: boolean | null; // Upstream preference, not proof an invitation will succeed.
  avatar_url?: string | null;
}

export interface GolaxyPlayerProfile extends Pick<GolaxyOnlinePlayer, 'user_id' | 'username' | 'rank' | 'wins' | 'losses' | 'is_self'> {
  followed: boolean | null;
}

export interface GolaxyPlayerGame {
  game_id: string;
  black: string | null;
  white: string | null;
  move_number: number | null;
  result: string | null;
  board_size: number | null;
}

export interface GolaxyRoom {
  room_id: string;
  room_number: string | null;
  room_type: string | null; // Verified game category (自由战 / 升降战), not gameroomType.
  handicap: number | null;
  black: Pick<GolaxyOnlinePlayer, 'user_id' | 'username' | 'rank'> | null;
  white: Pick<GolaxyOnlinePlayer, 'user_id' | 'username' | 'rank'> | null;
  phase: string | null;
  spectator_count: number | null; // No verified spectator membership count; currently null.
  move_number?: number | null;
  room_user_count?: number | null; // All room users, including players.
}

export interface GolaxySpectatorPosition {
  black_stones: string[];
  white_stones: string[];
  move_number: number;
  last_move: { color: 'B' | 'W'; coordinate: string | null } | null;
}

export interface GolaxySpectatorClock {
  remaining_seconds: number;
  period_seconds?: number | null;
  periods_remaining?: number | null;
}

/** One read-only, server-authoritative board position. Coordinates use Go notation such as Q16. */
export interface GolaxySpectatorSnapshot {
  room_id: string;
  game_id: string | null; // Null until matching upstream room/meta/state IDs establish identity.
  room_number: string | null;
  board_size: 19;
  black: { username: string; rank?: string | null } | null;
  white: { username: string; rank?: string | null } | null;
  black_stones: string[];
  white_stones: string[];
  move_number: number;
  phase: string | null;
  result: string | null;
  room_type: string | null;
  handicap: number | null;
  last_move: GolaxySpectatorPosition['last_move'];
  history: GolaxySpectatorPosition[];
  clocks: { black: GolaxySpectatorClock; white: GolaxySpectatorClock; active_color?: 'B' | 'W' | null } | null;
  members: { user_id: string; username: string; role: 'black' | 'white' | 'spectator' | null }[] | null;
}

export interface PlatformChallenge {
  platform: string;
  challenge_id: string;
  from_user: PlatformUser & { platform: string; rank_numeric: number };
  board_size: number;
  time_control: {
    system: string;
    main_time: number;
    period_time?: number | null;
    periods?: number | null;
    time_increment?: number | null;
    max_time?: number | null;
    stones_per_period?: number | null;
  };
  rules: string;
  ranked: boolean;
  handicap: number;
  komi: number | null;
}

export interface PlatformClockState {
  black_time: Record<string, unknown> | number;
  white_time: Record<string, unknown> | number;
  current_player: "B" | "W";
  paused?: boolean;
}

export type VisionReferenceStatus = 'current' | 'pending' | 'limited' | 'unavailable';

export interface VisionStatusResponse {
  enabled: boolean;
  camera_connected: boolean;
  pose_locked: boolean;
  sync_state: string;
  bound_session_id: string | null;
  recognition_ready?: boolean;
  led_connected?: boolean | null;
  reference_status?: VisionReferenceStatus;
  reference_reason?: string | null;
  reference_target_node_id?: number | null;
  reference_target_revision?: number | null;
  reference_source_node_id?: number | null;
  reference_source_revision?: number | null;
}

// Task 9: physical engine-move (Golaxy 隧道) error recovery. `col`/`row` are GTP/board
// space (row 0 = bottom) — see physical_play_orchestrator.py's enter_engine_error and
// the `physical_engine_error` WS broadcast (server.py _apply_engine_recovery_outcome).
export interface PhysicalEngineErrorState {
  col: number;
  row: number;
  attempts: number;
  detail: string;
  recovery_token: string;
}
export interface EngineMoveRetryResponse {
  ok: boolean;
  detail?: string;
  recovery_token?: string; // present (and NEW) only when ok:false — adopt it for the next retry
}
export interface EngineMoveCancelResponse {
  ok: boolean;
  awaiting_removal?: boolean;
}

export interface HintMove {
  gtp: string;
  coords: [number, number];
  vision_rc: [number, number];
  winrate: number | null;
  score_lead: number | null;
  visits: number | null;
  recommendation?: number | null;
}
export interface HintLease { channel: string; revision: number; }
export interface LiveHintLease extends HintLease { game_id: string; current_node_id: number; }
export type HintSource =
  | { kind: 'paid'; session_id: string; position_key: string; operation_id: string; lease: LiveHintLease }
  | { kind: 'personal' | 'professional'; report_id: number; move_number: number; lease: HintLease };
export interface HintResponse { moves: HintMove[]; engine: string; timeout_s: number; physical_lamps?: boolean; }

// Thrown by apiPost on a non-2xx HTTP response. Carries the numeric `status` so callers
// can distinguish a genuine server-side rejection (e.g. a 409 on a stale/consumed token)
// from a transient network failure — `fetch` itself throws a plain `TypeError`/`Error` for
// those (offline, DNS, connection reset), never an `ApiError`. Message format is
// unchanged (`Request failed <status>: <body>`) so existing text-based assertions
// (e.g. KifuPage.test.tsx's "Request failed 500") keep working.
export class ApiError extends Error {
  status: number;
  /**
   * 服务端 JSON body 里的 `detail`(FastAPI `HTTPException` 那一格),**原样**挂上:
   * 对象(`{ code, message }`,数子那三种 400)、字符串(绝大多数老端点),
   * body 不是 JSON 或没有这一格时是 `undefined`。按原因码出文案的一方读它,不要去 parse `message`。
   */
  detail?: unknown;
  conflictState?: GameState;
  constructor(status: number, message: string, detail?: unknown, conflictState?: GameState) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.conflictState = conflictState;
  }
}

export interface AuthToken {
  access_token: string;
  refresh_token?: string;
  token_type: string;
}
export interface PhoneChallengeRequest { phone: string; purpose: 'login' | 'reset'; flow_id: string; }
export interface PhonePasswordChallengeRequest { phone: string; purpose: 'login'; flow_id: string; }
export interface PhoneChallenge { challenge_id: string; retry_after: number; expires_in: number; delivery: 'sent' | 'unknown'; }
export interface PhoneLoginRequest { challenge_id: string; code: string; flow_id: string; }
export interface PhoneRegisterRequest extends PhoneLoginRequest { public_username: string; password: string; }
export interface PhoneContinueRequest extends PhoneLoginRequest { public_username: string; current_password?: string | null; }
export interface PhonePasswordRequest extends PhoneLoginRequest { new_password: string; }
export interface PhoneResetPasswordRequest extends PhoneLoginRequest { new_password: string; }
export type PhoneSignupGrantCredits = 0 | 2000 | 5000;
export const isPhoneSignupGift = (credits: unknown): credits is Exclude<PhoneSignupGrantCredits, 0> => credits === 2000 || credits === 5000;
export interface PhoneRegisterToken extends AuthToken { signup_grant_credits: PhoneSignupGrantCredits; }
export interface PhoneBindChallengeRequest { phone: string; purpose: 'bind'; flow_id: string; }
export interface PhoneBindRequest extends PhoneLoginRequest { current_password: string; }
export type PhoneBindingStatus = { bound: false } | { bound: true; masked_phone: string };
export type PhoneBindingResult = { bound: true; masked_phone: string; signup_grant_credits?: PhoneSignupGrantCredits };
export type PhoneAuthErrorCode = 'invalid_phone' | 'invalid_code' | 'challenge_invalid' | 'challenge_expired' |
  'challenge_used' | 'sms_limited' | 'otp_locked' | 'sms_unavailable' | 'sms_rejected' | 'identity_changed' | 'phone_verification_required' |
  'authentication_required' | 'bind_not_allowed' | 'phone_in_use' | 'bind_reauth_failed' | 'bind_reauth_locked' |
  'profile_required' | 'account_password_required' | 'invalid_public_username' | 'reserved_public_username' | 'public_username_taken' | 'invalid_password';
export interface PhoneAuthErrorDetail { code: PhoneAuthErrorCode; retry_after?: number; mode?: 'register' | 'complete'; }

// Auth errors carry only structured classifications, never raw upstream bodies
// (which may contain private request data).
async function phoneAuthPost<T>(path: string, payload: PhoneChallengeRequest | PhoneLoginRequest | PhoneRegisterRequest | PhoneContinueRequest | PhoneResetPasswordRequest, signal?: AbortSignal): Promise<T> {
  if (isStrictBoxKiosk) throw new ApiError(403, 'Direct login disabled', { code: 'identity_changed' });
  const response = await apiFetch(`/api/v1/auth/phone/${path}`, {
    method: 'POST', cache: 'no-store', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload), signal,
  });
  if (!response.ok) {
    let detail: unknown;
    try { detail = (await response.json()).detail; } catch { /* safe generic error below */ }
    throw new ApiError(response.status, 'Phone authentication failed', detail);
  }
  return response.json();
}

// Private operations use the caller's captured credential, with no mutable
// localStorage fallback. Cookie-only sessions retain same-origin credentials.
async function privatePhoneRequest<T>(path: string, token: string | null, signal?: AbortSignal, payload?: PhoneBindChallengeRequest | PhoneBindRequest | PhonePasswordChallengeRequest | PhonePasswordRequest): Promise<T> {
  if (isStrictBoxKiosk) throw new ApiError(403, 'Use launcher account', { code: 'bind_not_allowed' });
  const response = await apiFetch(`/api/v1/auth/phone/${path}`, {
    method: payload ? 'POST' : 'GET', credentials: 'same-origin', cache: 'no-store', signal,
    headers: { ...(token ? { Authorization: `Bearer ${token}` } : {}), ...(payload ? { 'Content-Type': 'application/json' } : {}) },
    ...(payload ? { body: JSON.stringify(payload) } : {}),
  });
  if (!response.ok) {
    let detail: unknown;
    try { detail = (await response.json()).detail; } catch { /* safe classification only */ }
    throw new ApiError(response.status, 'Phone binding failed', detail);
  }
  if (response.status === 204) return undefined as T;
  return response.json();
}

/* 严格盒端 SSO（kiosk 构建 + VITE_BOX_SSO_STRICT）那一档故意不持有 token，
   鉴权只走 HttpOnly 的 sb_go_token cookie，这里绝不能自己造 Bearer 头。 */
const isStrictBoxKiosk = __KIOSK_2D_ONLY__ && import.meta.env.VITE_BOX_SSO_STRICT === 'true';

/**
 * 统一取鉴权头。调用方没显式传 token 时，从 localStorage 兜底。
 *
 * 为什么必须兜底而不是逐个调用点补 token：后端 72 个端点挂着
 * `Depends(get_current_user)`，前端有一批 `apiPost(path, body)` 从来不传 token。
 * 这批调用在本机看着是好的 —— 因为 auth.py 的 _issue_loopback_sso_cookie 只在
 * hostname == 127.0.0.1 时发 `sb_token` cookie，而 box_sso.resolve_http_token 是
 * `cookie or header`，cookie 先赢。一换成 go.sailorvoyage.top / modelstella.com
 * 就没有那块 cookie，header 又是空的，于是 401。
 * 「研究 → 开始研究 卡在『正在连接研究会话…』不动」就是这么来的：
 * /api/analysis/scan 和 /api/analysis/progress 每秒 401，而轮询把异常吞了。
 * getState 上面那条注释记的是同一个坑的上一次发作 —— 那次只补了一个端点。
 *
 * 顺序上兜底是安全的：非严格档 cookie 优先于 header，所以盒端/本机行为不变；
 * 只有本来就没有 cookie 的远端会用上这个头。
 */
/**
 * 凭据允许为 `null`/`undefined` —— 那**不代表没登录**。严格盒端 SSO 里 JS 永远拿不到
 * token（身份在 HttpOnly `sb_go_token` cookie 里），所以这里第一行就直接返回 `{}`，
 * 由同源 cookie 去认证。**「该不该发请求」要判 `isAuthenticated`，不是判有没有 token。**
 */
export function authHeaders(token?: string | null): Record<string, string> {
  if (isStrictBoxKiosk) return {};
  let resolved = token;
  if (!resolved) {
    try {
      resolved = localStorage.getItem('token') ?? undefined;
    } catch {
      resolved = undefined;   // 隐私模式下 localStorage 会抛
    }
  }
  return resolved ? { Authorization: `Bearer ${resolved}` } : {};
}

async function withBoundedTimeout<T>(
  timeoutMs: number,
  run: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const operation = run(controller.signal);
  operation.catch(() => undefined);
  try {
    return await Promise.race([
      operation,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => {
          controller.abort();
          reject(new Error('Request timed out'));
        }, timeoutMs);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

export async function apiPost(
  path: string,
  payload: any,
  token?: string | null,
  options?: { timeoutMs?: number },
) {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...authHeaders(token),
    ...getCompanionWriteHeaders(path, payload),
  };
  const execute = async (signal?: AbortSignal) => {
    const response = await apiFetch(path, {
      method: "POST",
      headers,
      body: JSON.stringify(payload || {}),
      ...(signal ? { signal } : {}),
    });
    if (!response.ok) {
      const body = await response.text();
      let detail: unknown;
      let conflictState: GameState | undefined;
      try {
        const parsed = JSON.parse(body) as { detail?: unknown; state?: GameState };
        detail = parsed.detail;
        if (response.status === 409 && detail === 'seq_conflict' && parsed.state) {
          conflictState = parsed.state;
          notifySeqConflict(payload, parsed.state);
        }
      } catch {
        detail = undefined; // 不是 JSON(网关 502 页)或 JSON 是 null —— 没有 detail 可读
      }
      throw new ApiError(response.status, `Request failed ${response.status}: ${body}`, detail, conflictState);
    }
    return response.json();
  };
  if (options?.timeoutMs) {
    return withBoundedTimeout(options.timeoutMs, (signal) => execute(signal));
  }
  return execute();
}

export interface VisionRecoveryIdentity {
  ok: true;
  recovery_id: string;
  session_id: string;
  game_id: string;
  current_node_id: number;
}

export interface VisionReviewConfirmPayload {
  session_id: string;
  coords: [number, number];
  expected_node_id?: number | null;
  expected_color?: 'B' | 'W' | null;
  source?: string;
  binding_epoch?: number | null;
  expected_revision?: number | null;
  observation_seq?: number | null;
  conflict_id?: string | null;
}

export interface VisionReviewConfirmResponse {
  ok: boolean;
  session_id: string;
  state?: GameState;
  source?: string;
  game_ended?: boolean;
}

export interface VisionReviewResamplePayload {
  session_id?: string | null;
  conflict_id?: string | null;
}

export interface VisionDetectedBoardResponse {
  board: number[][];
  observation_seq?: number;
  camera_stream_generation?: number;
  camera_frame_seq?: number;
  camera_frame_ts?: number;
  frame_usable?: boolean;
}

export type RecoveryRefreshResult = 'applied' | 'already-current' | 'superseded';

export const API = {
  createPhoneChallenge: (payload: PhoneChallengeRequest, signal?: AbortSignal): Promise<PhoneChallenge> => phoneAuthPost('challenges', payload, signal),
  phoneLogin: (payload: PhoneLoginRequest, signal?: AbortSignal): Promise<AuthToken> => phoneAuthPost('login', payload, signal),
  phoneContinue: (payload: PhoneContinueRequest, signal?: AbortSignal): Promise<PhoneRegisterToken> => phoneAuthPost('continue', payload, signal),
  phoneResetPassword: (payload: PhoneResetPasswordRequest, signal?: AbortSignal): Promise<AuthToken> => phoneAuthPost('reset-password', payload, signal),
  phonePassword: (payload: PhonePasswordRequest, token: string | null, signal?: AbortSignal): Promise<void> => privatePhoneRequest('password', token, signal, payload),
  createPhonePasswordChallenge: (payload: PhonePasswordChallengeRequest, token: string | null, signal?: AbortSignal): Promise<PhoneChallenge> => privatePhoneRequest('challenges', token, signal, payload),
  phoneRegister: (payload: PhoneRegisterRequest, signal?: AbortSignal): Promise<PhoneRegisterToken> => phoneAuthPost('register', payload, signal),
  phoneStatus: (token: string | null, signal?: AbortSignal): Promise<PhoneBindingStatus> => privatePhoneRequest('status', token, signal),
  createPhoneBindChallenge: (payload: PhoneBindChallengeRequest, token: string | null, signal?: AbortSignal): Promise<PhoneChallenge> => privatePhoneRequest('challenges', token, signal, payload),
  phoneBind: (payload: PhoneBindRequest, token: string | null, signal?: AbortSignal): Promise<PhoneBindingResult> => privatePhoneRequest('bind', token, signal, payload),
  engineHealth: async (): Promise<EngineHealthResponse> => {
    const response = await apiFetch('/api/v1/health');
    if (!response.ok) throw new Error(`Failed to get engine health (${response.status})`);
    return response.json();
  },
  createSession: (token?: string): Promise<SessionResponse> => apiPost("/api/session", {}, token),
  /* 本地对局「退出不保存」:删掉进程里这个会话,什么都不落账。
     研究页那两处(`useResearchSession.ts`、galaxy `ResearchPage.tsx`)是裸 fetch 且吞掉失败 ——
     那边是「离开时顺手收拾」;这里失败了**不能装作已退出**,所以抛。 */
  deleteSession: async (sessionId: string): Promise<void> => {
    await withBoundedTimeout(10_000, async (signal) => {
      const response = await apiFetch(`/api/session/${encodeURIComponent(sessionId)}`, {
        method: "DELETE",
        headers: authHeaders(),
        signal,
      });
      if (!response.ok) {
        const body = await response.text();
        throw new ApiError(response.status, `Request failed ${response.status}: ${body}`);
      }
    });
  },
  // GET /api/state requires an authenticated user (server.py: Depends(get_current_user)).
  // It used to send no Authorization header, which only worked because the server also
  // accepts the `sb_token` cookie -- and that cookie is issued ONLY on the 127.0.0.1
  // loopback host (auth.py _issue_loopback_sso_cookie, whose whole point is to leave the
  // Galaxy JSON-token flow alone). So it passed on a kiosk and 401'd on Galaxy, where the
  // game page then showed "Failed to connect to game" with no way to recover.
  getState: async (sessionId: string, token?: string): Promise<SessionResponse> => {
    const params = new URLSearchParams({ session_id: sessionId });
    const headers: Record<string, string> = authHeaders(token);
    const response = await apiFetch(`/api/state?${params.toString()}`, { headers });
    if (!response.ok) throw new ApiError(response.status, "Failed to get state");
    return { session_id: sessionId, state: (await response.json()).state };
  },
  playMove: (sessionId: string, coords: { x: number; y: number } | null, token?: string): Promise<SessionResponse> =>
    apiPost("/api/move", {
      session_id: sessionId,
      coords: coords ? [coords.x, coords.y] : null,
      pass_move: coords === null,
    }, token),
  confirmLocalMove: (request: LocalConfirmRequest, token?: string): Promise<SessionResponse & { accepted: boolean }> =>
    apiPost('/api/local/confirm', request, token, { timeoutMs: 15_000 }),
  readyLocalGame: (session_id: string, expected_game_id: string, input: 'screen' | 'physical', token?: string): Promise<SessionResponse> =>
    apiPost('/api/local/ready', { session_id, expected_game_id, input }, token, { timeoutMs: 15_000 }),
  undo: (sessionId: string, nTimes: number | string = 1): Promise<SessionResponse> =>
    apiPost("/api/undo", { session_id: sessionId, n_times: nTimes }),
  redo: (sessionId: string, nTimes: number = 1): Promise<SessionResponse> =>
    apiPost("/api/redo", { session_id: sessionId, n_times: nTimes }),
  newGame: (sessionId: string, settings?: any): Promise<SessionResponse> =>
    apiPost("/api/new-game", { session_id: sessionId, ...settings }),
  gameSetup: (sessionId: string, mode: string, settings: any): Promise<SessionResponse> =>
    apiPost("/api/game/setup", { session_id: sessionId, mode, settings }),
  aiMove: (sessionId: string): Promise<SessionResponse> =>
    apiPost("/api/ai-move", { session_id: sessionId }),
  navigate: (sessionId: string, nodeId?: number, token?: string): Promise<SessionResponse> =>
    apiPost("/api/nav", { session_id: sessionId, node_id: nodeId }, token),
  loadSGF: (sessionId: string, sgf: string, skipAnalysis: boolean = false): Promise<SessionResponse> =>
    apiPost("/api/sgf/load", { session_id: sessionId, sgf, skip_analysis: skipAnalysis }),
  saveSGF: async (sessionId: string): Promise<{ sgf: string }> => {
    const params = new URLSearchParams({ session_id: sessionId });
    const response = await apiFetch(`/api/sgf/save?${params.toString()}`);
    if (!response.ok) throw new Error("Failed to save SGF");
    return response.json();
  },
  /* `GET /api/config` 现在要求「这局是你的」（server.py 的 guard_session_reader），
     所以这个裸 fetch 必须带上凭据 —— 与 `getState` 上面那条注释记的是同一个坑：
     不带头时它只在 127.0.0.1 上靠 loopback 的 `sb_token` cookie 侥幸通过，
     在 galaxy 上会 401，而唯一的调用方（ZenMode 的 AI 设置对话框）catch 里只有
     console.error，屏上什么都不会说。 */
  getConfig: async (sessionId: string, setting: string, token?: string): Promise<any> => {
    const params = new URLSearchParams({ session_id: sessionId, setting });
    const response = await apiFetch(`/api/config?${params.toString()}`, { headers: authHeaders(token) });
    if (!response.ok) throw new Error("Failed to get config");
    return (await response.json()).value;
  },
  updateConfig: (sessionId: string, setting: string, value: any): Promise<SessionResponse> =>
    apiPost("/api/config", { session_id: sessionId, setting, value }),
  updateConfigBulk: (sessionId: string, updates: Record<string, any>): Promise<SessionResponse> =>
    apiPost("/api/config/bulk", { session_id: sessionId, updates }),
  updatePlayer: (sessionId: string, bw: string, playerType?: string, playerSubtype?: string, name?: string): Promise<SessionResponse> =>
    apiPost("/api/player", { session_id: sessionId, bw, player_type: playerType, player_subtype: playerSubtype, name }),
  swapPlayers: (sessionId: string): Promise<SessionResponse> =>
    apiPost("/api/player/swap", { session_id: sessionId }),
  /* `color` 只给本地对局(pvp_local):后端对 pvp_local **必须**带、对其它模式**带了就 400**
     ⇒ 没给时 body 里绝不能出现这个键。 */
  resign: (sessionId: string, token?: string, color?: 'B' | 'W'): Promise<EndGameResponse> =>
    apiPost("/api/resign", color ? { session_id: sessionId, color } : { session_id: sessionId }, token, { timeoutMs: 15_000 }),
  timeout: (sessionId: string, token?: string, expect?: {
    expected_game_id: string; expected_node_id: number; color: 'B' | 'W';
  }): Promise<EndGameResponse> =>
    apiPost("/api/timeout", { session_id: sessionId, ...expect }, token, { timeoutMs: 15_000 }),
  requestCount: (sessionId: string, token?: string): Promise<any> =>
    apiPost("/api/count/request", { session_id: sessionId }, token, { timeoutMs: 15_000 }),
  lobbyTerritory: (sessionId: string, token?: string): Promise<LobbyTerritoryResult> =>
    apiPost("/api/pvp/territory", { session_id: sessionId }, token),
  respondCount: (sessionId: string, accept: boolean, token?: string): Promise<any> =>
    apiPost("/api/count/respond", { session_id: sessionId, accept }, token, { timeoutMs: 15_000 }),
  pauseTimer: (sessionId: string): Promise<SessionResponse> =>
    apiPost("/api/timer/pause", { session_id: sessionId }),
  rotate: (sessionId: string): Promise<SessionResponse> =>
    apiPost("/api/rotate", { session_id: sessionId }),
  showPV: (sessionId: string, pv: string): Promise<SessionResponse> =>
    apiPost("/api/analysis/show-pv", { session_id: sessionId, pv }),
  clearPV: (sessionId: string): Promise<SessionResponse> =>
    apiPost("/api/analysis/clear-pv", { session_id: sessionId }),
  findMistake: (sessionId: string, fn: "redo" | "undo"): Promise<SessionResponse> =>
    apiPost("/api/nav/mistake", { session_id: sessionId, fn }),
  setMode: (sessionId: string, mode: string): Promise<SessionResponse> =>
    apiPost("/api/mode", { session_id: sessionId, mode }),
  deleteNode: (sessionId: string, nodeId?: number): Promise<SessionResponse> =>
    apiPost("/api/node/delete", { session_id: sessionId, node_id: nodeId }),
  pruneBranch: (sessionId: string, nodeId?: number): Promise<SessionResponse> =>
    apiPost("/api/node/prune", { session_id: sessionId, node_id: nodeId }),
  makeMainBranch: (sessionId: string, nodeId?: number): Promise<SessionResponse> =>
    apiPost("/api/node/make-main", { session_id: sessionId, node_id: nodeId }),
  toggleCollapse: (sessionId: string, nodeId?: number): Promise<SessionResponse> =>
    apiPost("/api/node/toggle-collapse", { session_id: sessionId, node_id: nodeId }),
  toggleUI: (sessionId: string, setting: string): Promise<SessionResponse> =>
    apiPost("/api/ui/toggle", { session_id: sessionId, setting }),
  analyze: (sessionId: string, payload: any): Promise<any> =>
    apiPost("/api/v1/analysis/analyze", { session_id: sessionId, payload }),
  analyzeGame: (sessionId: string, visits?: number, mistakes_only: boolean = false): Promise<SessionResponse> =>
    apiPost("/api/analysis/game", { session_id: sessionId, visits, mistakes_only }),
  analysisScan: (sessionId: string, visits?: number): Promise<SessionResponse> =>
    apiPost("/api/analysis/scan", { session_id: sessionId, visits }),
  quickAnalyze: (params: {
    moves: string[][]; initial_stones?: string[][]; board_size?: number; komi?: number; rules?: string; max_visits?: number;
  }, token?: string): Promise<any> =>
    apiPost("/api/v1/analysis/quick-analyze", params, token),
  // On-demand analysis of the current position (kiosk 领地/图表 in board mode, where per-move
  // auto-eval is suppressed). Result streams back over the game WebSocket, not this response.
  analyzeCurrent: (sessionId: string): Promise<any> =>
    apiPost("/api/analysis/current", { session_id: sessionId }),
  analysisProgress: async (sessionId: string, token?: string): Promise<{ session_id: string; analyzed: number; total: number }> => {
    const response = await apiFetch(`/api/analysis/progress?session_id=${sessionId}`, { headers: authHeaders(token) });
    if (!response.ok) throw new ApiError(response.status, `Failed to fetch analysis progress (${response.status})`);
    return response.json();
  },
  getGameReport: (sessionId: string, depth_filter?: number[]): Promise<any> => 
    apiPost("/api/analysis/report", { session_id: sessionId, depth_filter }),
  getAIConstants: async (): Promise<{ strategies: string[], options: Record<string, any>, key_properties: string[], default_strategy: string }> => {
    const response = await apiFetch('/api/ai-constants');
    if (!response.ok) throw new Error("Failed to fetch AI constants");
    return response.json();
  },
  estimateRank: (strategy: string, settings: any): Promise<{ rank: string }> =>
    apiPost("/api/ai/estimate-rank", { strategy, settings }),
  getLadderRungs: async (): Promise<{ rungs: LadderRung[] }> => {
    const response = await apiFetch('/api/ladder-rungs');
    if (!response.ok) throw new Error("Failed to fetch ladder rungs");
    return response.json();
  },
  getTranslations: async (lang: string) => {
    const params = new URLSearchParams({ lang });
    const response = await apiFetch(`/api/translations?${params.toString()}`);
    if (!response.ok) throw new Error("Failed to fetch translations");
    return response.json();
  },
  login: async (username: string, password: string): Promise<{ access_token: string, token_type: string }> => {
    const response = await apiFetch("/api/v1/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    if (!response.ok) {
      const body = await response.text();
      throw new Error(`Login failed ${response.status}: ${body}`);
    }
    return response.json();
  },
  register: async (username: string, password: string): Promise<any> => {
    const response = await apiFetch("/api/v1/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    if (!response.ok) {
      const body = await response.text();
      throw new Error(`Registration failed ${response.status}: ${body}`);
    }
    return response.json();
  },
  getMe: async (token: string): Promise<any> => {
    const response = await apiFetch("/api/v1/auth/me", {
      headers: { "Authorization": `Bearer ${token}` },
    });
    if (!response.ok) throw new Error("Failed to get user info");
    return response.json();
  },
  followUser: async (token: string, username: string): Promise<any> => {
    const response = await apiFetch(`/api/v1/users/follow/${username}`, {
      method: "POST",
      headers: { "Authorization": `Bearer ${token}` },
    });
    if (!response.ok) throw new Error("Failed to follow user");
    return response.json();
  },
  unfollowUser: async (token: string, username: string): Promise<any> => {
    const response = await apiFetch(`/api/v1/users/follow/${username}`, {
      method: "DELETE",
      headers: { "Authorization": `Bearer ${token}` },
    });
    if (!response.ok) throw new Error("Failed to unfollow user");
    return response.json();
  },
  getFollowing: async (token: string): Promise<any[]> => {
    const response = await apiFetch("/api/v1/users/following", {
      headers: { "Authorization": `Bearer ${token}` },
    });
    if (!response.ok) throw new Error("Failed to get following list");
    return response.json();
  },
  getFollowers: async (token: string): Promise<any[]> => {
    const response = await apiFetch("/api/v1/users/followers", {
      headers: { "Authorization": `Bearer ${token}` },
    });
    if (!response.ok) throw new Error("Failed to get followers list");
    return response.json();
  },
  leaveMultiplayerGame: (sessionId: string, token: string): Promise<any> =>
    apiPost("/api/multiplayer/leave", { session_id: sessionId }, token),

  // Vision API
  visionStatus: (): Promise<VisionStatusResponse> =>
    apiFetch("/api/v1/vision/status").then(r => r.json()),
  visionConfirmPoseLock: (): Promise<void> =>
    apiPost("/api/v1/vision/pose-lock/confirm", {}),
  visionBind: (sessionId: string): Promise<void> =>
    apiPost("/api/v1/vision/bind", { session_id: sessionId }, undefined, { timeoutMs: 15_000 }),
  visionUnbind: (): Promise<void> =>
    apiPost("/api/v1/vision/unbind", {}, undefined, { timeoutMs: 10_000 }),
  // adopt='digital' (default): trust-digital recovery — re-baseline to the game, clear the
  // stuck removal/pause. adopt='physical': accept the camera board as-is (ambiguous 忽略) so
  // the ignored stone isn't re-detected.
  visionResetSync: (adopt: 'digital' | 'physical' = 'digital'): Promise<void> =>
    apiPost("/api/v1/vision/sync/reset", { adopt }),
  // Scoped digital recovery waits for the worker's exact-frame acknowledgement.
  // Bound the entire response (including JSON), since a lost response must stay retryable.
  visionVerifySync: async (sessionId: string, gameId: string): Promise<VisionRecoveryIdentity> => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      return await Promise.race([
        (async () => {
          const response = await apiFetch('/api/v1/vision/sync/reset', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...authHeaders() },
            body: JSON.stringify({ adopt: 'digital', session_id: sessionId, game_id: gameId }),
            signal: controller.signal,
          });
          if (!response.ok) throw new ApiError(response.status, 'Vision recovery failed');
          return await response.json() as VisionRecoveryIdentity;
        })(),
        new Promise<never>((_, reject) => {
          timer = setTimeout(() => {
            reject(new Error('盘面核对超时，请重试'));
            controller.abort();
          }, 10_000);
        }),
      ]);
    } finally {
      clearTimeout(timer);
    }
  },
  // 「不是落子」:用户否认了疑似落子弹窗指的那一格。存下那一格此刻的像素,只要它还长成
  // 那样就不再被识别成子;像素一变标签自动失效。与 visionResetSync('physical') 相反 ——
  // 那条路是把假阳性收进基线当成现实。
  visionDenyStone: (row: number, col: number): Promise<void> =>
    apiPost("/api/v1/vision/deny-stone", { row, col }),
  visionSetupMode: (targetBoard: number[][], setupId?: string): Promise<void> =>
    apiPost("/api/v1/vision/setup-mode", { target_board: targetBoard, ...(setupId !== undefined ? { setup_id: setupId } : {}) }),
  visionMonitor: (active: boolean): Promise<void> =>
    apiPost("/api/v1/vision/monitor", { active }),
  visionPause: (paused: boolean): Promise<void> =>
    apiPost("/api/v1/vision/pause", { paused }),
  visionMoveDetection: (armed: boolean): Promise<void> =>
    apiPost("/api/v1/vision/move-detection", { armed }),
  visionExpectedBoard: (board: number[][]): Promise<void> =>
    apiPost("/api/v1/vision/expected-board", { board }),
  visionMonitorStep: (payload: {
    monitor?: boolean;
    paused?: boolean;
    armed?: boolean;
    expected_board?: number[][];
    setup_target?: number[][];
    setup_id?: string;
  }): Promise<void> =>
    apiPost("/api/v1/vision/monitor-step", payload),
  // 摄像头此刻看到的整盘(识别坐标)。摆谱「摆好了，继续」拿它当 setup 目标 —— 整盘逐子精确匹配
  // 在中后盘可能被一颗认不稳的子卡住,按现状接着摆是唯一不改后端的出口。
  visionDetectedBoard: (): Promise<VisionDetectedBoardResponse> =>
    apiFetch("/api/v1/vision/detected-board").then(r => r.json()),
  visionConfirmReviewMove: (payload: VisionReviewConfirmPayload, token?: string): Promise<VisionReviewConfirmResponse> =>
    apiPost("/api/v1/vision/review/confirm", payload, token, { timeoutMs: 15_000 }),
  visionResampleReview: (payload?: VisionReviewResamplePayload, token?: string): Promise<{ ok: boolean }> =>
    apiPost("/api/v1/vision/review/resample", payload ?? {}, token, { timeoutMs: 10_000 }),
  // Task 9: engine-move recovery dialog actions. 200 {ok:false, recovery_token} is a
  // normal "failed again" outcome (NOT an HTTP error); a 409 (stale/consumed token) DOES
  // reject via apiPost's !response.ok throw — callers treat that as "recovery expired".
  visionEngineMoveRetry: (sessionId: string, recoveryToken: string, token?: string): Promise<EngineMoveRetryResponse> =>
    apiPost("/api/v1/vision/engine-move/retry", { session_id: sessionId, recovery_token: recoveryToken }, token, { timeoutMs: 15_000 }),
  visionEngineMoveCancel: (sessionId: string, recoveryToken: string, token?: string): Promise<EngineMoveCancelResponse> =>
    apiPost("/api/v1/vision/engine-move/cancel", { session_id: sessionId, recovery_token: recoveryToken }, token, { timeoutMs: 15_000 }),

  // AI Hint API (free games only)
  hint: (sessionId: string, topN?: number, lamps?: LiveHintLease): Promise<HintResponse> =>
    apiPost("/api/v1/hint", { session_id: sessionId, top_n: topN ?? null, lamps }),
  hintShow: (source: HintSource, token?: string | null): Promise<{ ok: boolean; physical_lamps?: boolean }> =>
    apiPost("/api/v1/hint/show", source, token),
  hintDismiss: (lease: HintLease, token?: string | null): Promise<{ ok: boolean; physical_lamps?: boolean }> =>
    apiPost("/api/v1/hint/dismiss", lease, token),

  logout: async (token?: string): Promise<any> => {
    const request: RequestInit = { method: "POST" };
    if (token) request.headers = { "Authorization": `Bearer ${token}` };
    const response = await apiFetch("/api/v1/auth/logout", {
      ...request,
    });
    if (!response.ok) {
      // Don't throw on logout failure - still proceed with local cleanup
      console.warn("Server logout failed, proceeding with local cleanup");
    }
    return response.ok ? response.json() : { status: "local_only" };
  },

  // --- Cross-platform online play ---
  platformLogin: (
    platform: string,
    credentials: { username: string; password?: string; sms_code?: string },
    token: string | null | undefined,
  ) => apiPost(`/api/v1/platforms/${platform}/login`, credentials, token),
  platformSmsRequest: (platform: string, phone: string, token: string | null | undefined) =>
    apiPost(`/api/v1/platforms/${platform}/sms/request`, { phone }, token),
  platformEngineLevels: async (platform: string, token: string | null | undefined): Promise<{ levels: EngineLevel[] }> => {
    const response = await apiFetch(`/api/v1/platforms/${platform}/engine/levels`, {
      headers: authHeaders(token),
    });
    if (!response.ok) throw new Error("Failed to get engine levels");
    return response.json();
  },
  platformEngineStart: (
    platform: string,
    body: { level: number; human_color: "B" | "W" | "nigiri"; handicap: number },
    token: string | null | undefined,
  ): Promise<{ session_id: string; human_color?: "B" | "W" }> =>
    apiPost(`/api/v1/platforms/${platform}/engine/start`, body, token),
  platformEngineAnalysis: (
    platform: string,
    sessionId: string,
    kind: "area" | "options" | "judge" | "variation",
    token: string | null | undefined,
    lamps?: LiveHintLease,
  ): Promise<EngineAnalysisResponse> =>
    apiPost(`/api/v1/platforms/${platform}/engine/analysis`, { session_id: sessionId, kind, lamps }, token),
  platformEngineItems: async (platform: string, token: string | null | undefined): Promise<EngineItemCounts> => {
    const response = await apiFetch(`/api/v1/platforms/${platform}/engine/items`, {
      headers: authHeaders(token),
    });
    if (!response.ok) throw new Error("Failed to get engine item counts");
    return response.json();
  },
  platformLogout: async (platform: string, token: string | null | undefined): Promise<{ status: string; platform: string }> => {
    const response = await apiFetch(`/api/v1/platforms/${platform}/logout`, {
      method: "DELETE",
      headers: authHeaders(token),
    });
    if (!response.ok) throw new ApiError(response.status, `Logout failed: ${response.status}`);
    return response.json();
  },
  platformStatus: async (token: string | null | undefined): Promise<PlatformStatusResponse> => {
    const response = await apiFetch("/api/v1/platforms/status", {
      headers: authHeaders(token),
    });
    if (!response.ok) throw new Error("Failed to get platform status");
    return response.json();
  },
  platformUsers: async <T extends PlatformUser | GolaxyOnlinePlayer = PlatformUser>(platform: string, token: string | null | undefined, query?: string, lobby?: { page: number; filter: 'all' | 'same_level' | 'following' }): Promise<{ users: T[] }> => {
    const search = new URLSearchParams();
    if (query) search.set('q', query);
    if (lobby) { search.set('page', String(lobby.page)); search.set('filter', lobby.filter); }
    const params = search.size ? `?${search}` : '';
    const response = await apiFetch(`/api/v1/platforms/${platform}/users${params}`, {
      headers: authHeaders(token),
    });
    if (!response.ok) throw new ApiError(response.status, `Failed to get users (${response.status})`);
    return response.json();
  },
  platformPlayerProfile: async (platform: string, peerCode: string, token: string | null | undefined): Promise<{ profile: GolaxyPlayerProfile }> => {
    const response = await apiFetch(`/api/v1/platforms/${platform}/users/${encodeURIComponent(peerCode)}/profile`, {
      headers: authHeaders(token),
    });
    if (!response.ok) throw new ApiError(response.status, `Failed to get player profile (${response.status})`);
    return response.json();
  },
  platformPlayerGames: async (platform: string, peerCode: string, token: string | null | undefined, page = 0): Promise<{ total: number | null; games: GolaxyPlayerGame[] }> => {
    const response = await apiFetch(`/api/v1/platforms/${platform}/users/${encodeURIComponent(peerCode)}/games?page=${page}`, {
      headers: authHeaders(token),
    });
    if (!response.ok) throw new ApiError(response.status, `Failed to get player games (${response.status})`);
    return response.json();
  },
  platformFollowPlayer: async (platform: string, peerCode: string, follow: boolean, token: string | null | undefined): Promise<{ profile: GolaxyPlayerProfile }> => {
    const response = await apiFetch(`/api/v1/platforms/${platform}/users/${encodeURIComponent(peerCode)}/follow`, {
      method: follow ? 'POST' : 'DELETE',
      headers: authHeaders(token),
    });
    if (!response.ok) throw new ApiError(response.status, `Failed to change player follow (${response.status})`);
    return response.json();
  },
  platformRooms: async (platform: string, token: string | null | undefined, page?: number): Promise<{ rooms: GolaxyRoom[] }> => {
    const params = page === undefined ? '' : `?page=${page}`;
    const response = await apiFetch(`/api/v1/platforms/${platform}/rooms${params}`, {
      headers: authHeaders(token),
    });
    if (!response.ok) throw new ApiError(response.status, `Failed to get rooms (${response.status})`);
    return response.json();
  },
  platformRoomSnapshot: async (roomId: string, token: string | null | undefined, signal?: AbortSignal): Promise<GolaxySpectatorSnapshot> => {
    const response = await apiFetch(`/api/v1/platforms/golaxy/rooms/${encodeURIComponent(roomId)}/snapshot`, {
      headers: authHeaders(token),
      signal,
    });
    if (!response.ok) throw new ApiError(response.status, `Failed to get room snapshot (${response.status})`);
    return response.json();
  },
  platformChallenges: async (platform: string, token: string | null | undefined): Promise<{ challenges: PlatformChallenge[] }> => {
    const response = await apiFetch(`/api/v1/platforms/${platform}/challenges`, {
      headers: authHeaders(token),
    });
    if (!response.ok) throw new Error("Failed to get challenges");
    return response.json();
  },
  platformSendChallenge: (platform: string, data: object, token: string | null | undefined): Promise<{ challenge_id: string }> =>
    apiPost(`/api/v1/platforms/${platform}/challenge`, data, token),
  platformAcceptChallenge: (platform: string, challengeId: string, token: string | null | undefined): Promise<{ session_id: string; game?: unknown }> =>
    apiPost(`/api/v1/platforms/${platform}/challenge/accept`, { challenge_id: challengeId }, token),
  platformActiveGame: async (platform: string, token: string | null | undefined): Promise<{ session_id: string | null; pending_challenge_id?: string | null }> => {
    const response = await apiFetch(`/api/v1/platforms/${platform}/active-game`, { headers: authHeaders(token) });
    if (!response.ok) throw new Error('Failed to get active platform game');
    return response.json();
  },
  platformOgsScoring: (sessionId: string, action: 'accept' | 'reject', token: string | null | undefined): Promise<{ status: 'pending' }> =>
    apiPost('/api/v1/platforms/ogs/scoring', { session_id: sessionId, action }, token),
  platformDeclineChallenge: (platform: string, challengeId: string, token: string | null | undefined) =>
    apiPost(`/api/v1/platforms/${platform}/challenge/decline`, { challenge_id: challengeId }, token),
  platformStartAutomatch: (platform: string, prefs: object, token: string | null | undefined) =>
    apiPost(`/api/v1/platforms/${platform}/automatch/start`, prefs, token),
  platformCancelAutomatch: (platform: string, token: string | null | undefined) =>
    apiPost(`/api/v1/platforms/${platform}/automatch/cancel`, {}, token),

  // Golaxy 扫码登录 (Task 6a/6b) — three thin client calls only, no component wiring here.
  platformScanStart: (
    platform: string,
    token: string | null | undefined,
  ): Promise<{ scan_id: string; payload: string; expires_at: number }> =>
    apiPost(`/api/v1/platforms/${platform}/scan/start`, {}, token),
  platformScanState: async (
    platform: string,
    scanId: string,
    token: string | null | undefined,
  ): Promise<{ state: string }> => {
    const response = await apiFetch(
      `/api/v1/platforms/${platform}/scan/state?scan_id=${encodeURIComponent(scanId)}`,
      { headers: authHeaders(token) },
    );
    if (!response.ok) throw new Error(`Failed to poll scan state: ${response.status}`);
    return response.json();
  },
  platformScanConfirm: (
    platform: string,
    scanId: string,
    token: string | null | undefined,
  ): Promise<{ connected: boolean; display_name: string }> =>
    apiPost(`/api/v1/platforms/${platform}/scan/confirm`, { scan_id: scanId }, token),
};
