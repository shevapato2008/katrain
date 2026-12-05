import { apiFetch } from '../utils/apiBase';
// Geometry lock API (empty-board zero-touch calibration). Used by the setup page
// to lock the board geometry that 摆谱 capture + QA depend on.

const API_BASE = '/api/v1/geometry';

export interface GeometryLockResult {
  ok: boolean;
  reason?: string;
  confidence?: number;
  nmatch?: number;
  empty_self_check?: { black: number; white: number };
  led_cleared?: boolean;
}

export type GeometryPhase =
  | 'disabled' | 'required' | 'waiting_empty' | 'waiting_stable' | 'converging_exposure' | 'dark_reference'
  | 'flashing_corners' | 'verifying' | 'building_baseline'
  | 'obstructed' | 'lighting_paused' | 'lighting_rechecking'
  | 'ready' | 'degraded' | 'failed' | 'cancelled';

export type GeometryPauseReason =
  | 'board_motion' | 'board_occluded' | 'frame_overexposed' | 'frame_underexposed';

export interface GeometryPoint {
  row: number;
  col: number;
  x: number;
  y: number;
}

export interface GeometryAnchor extends GeometryPoint {
  color: string;
}

export interface GeometryCorner extends GeometryPoint {
  label: string;
}

export interface GeometryLayout {
  revision: number;
  phase: GeometryPhase;
  stale: boolean;
  frame: { width: number; height: number };
  out_size: number;
  /** Board-cell margin the warped-stream is rendered with (backend DEFAULT_MARGIN_CELLS); the
   *  warped overlay insets the grid by this much so it aligns with the wood-bordered image.
   *  Optional for backward-compat with an older backend (absent → 0 = flush grid). */
  warped_margin_cells?: number;
  corners: GeometryCorner[];
  points: [number, number][][];
}

export type LightingReason = 'frame_overexposed' | 'frame_underexposed';

export interface GeometryExposureMetrics {
  median: number;
  clip_frac: number;
  shadow_frac: number;
  reason?: LightingReason | null;
  confirmed?: boolean;
}

export interface GeometryAnchorAttempt {
  row: number;
  col: number;
  color: string;
  level: number;
  ok?: boolean;
  peak?: number | null;
  area?: number | null;
  margin?: number | null;
  reason?: string | null;
  roi_fallback?: boolean;
}

export interface GeometryMetrics {
  inlier_count?: number | null;
  rms_residual?: number | null;
  max_residual?: number | null;
  exposure?: GeometryExposureMetrics | null;
  attempts?: GeometryAnchorAttempt[];
  relocated?: number;
  shift_cells?: number;
  drift_response?: number;
}

export interface GeometryStatus {
  phase: GeometryPhase;
  /** 失败或取消前的真实阶段；旧服务端可能不提供。 */
  stopped_phase?: GeometryPhase | null;
  session_calibrated: boolean;
  last_valid: boolean;
  progress?: { current: number; total: number };
  error?: string | null;
  pause_reason?: GeometryPauseReason | null;
  grid_warning?: 'grid_not_visible' | null;
  metrics?: GeometryMetrics;
  geometry_revision?: number;
  detected_anchors?: GeometryAnchor[];
  /** 最近一次外框重定位为什么没成(`no_board_detected` / `orientation_ambiguous` / `moved_too_far` / `delivery_failed` …);成了或没试过为 null。 */
  relocate_error?: string | null;
  /** 当前这把锁已知对不上盘(降级过、之后还没换过锁)。为真时「沿用上次标定」服务端一定拒绝。 */
  lock_moved?: boolean;
  capabilities: {
    camera_ready: boolean;
    led_ready: boolean | null;
    geometry_ready: boolean;
    recognition_ready?: boolean;
    model_ready?: boolean;
  };
}

const CANCEL_TIMEOUT_MS = 10_000;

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
          reject(new Error('geometry request timed out'));
        }, timeoutMs);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}

const json = async <T>(res: Response): Promise<T> => {
  if (!res.ok) throw new Error(`geometry request failed ${res.status}`);
  return res.json();
};

export interface GeometryPreflightResult {
  ready: boolean;
  reason?: string;
  status: GeometryStatus;
}

export const GeometryAPI = {
  preflight: async (): Promise<GeometryPreflightResult> => json(await apiFetch(`${API_BASE}/preflight`, {
    method: 'POST', signal: AbortSignal.timeout(15000),
  })),
  lock: async (): Promise<GeometryLockResult> => {
    const res = await apiFetch(`${API_BASE}/lock`, { method: 'POST' });
    if (!res.ok) throw new Error(`geometry/lock failed ${res.status}`);
    return res.json();
  },
  status: async (): Promise<GeometryStatus> => {
    const res = await apiFetch(`${API_BASE}/status`);
    const data = await json<GeometryStatus & { locked?: boolean }>(res);
    if (data.phase) return data;
    return {
      phase: 'disabled',
      session_calibrated: false,
      last_valid: Boolean(data.locked),
      capabilities: { camera_ready: false, led_ready: data.capabilities?.led_ready ?? null, geometry_ready: false },
    };
  },
  calibrate: async (trigger: 'auto' | 'manual'): Promise<GeometryStatus> => json(await apiFetch(`${API_BASE}/calibrate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ trigger, empty_confirmed: true }),
  })),
  confirmExisting: async (): Promise<GeometryStatus> => json(await apiFetch(`${API_BASE}/confirm-existing`, { method: 'POST' })),
  cancel: async (): Promise<GeometryStatus> => withBoundedTimeout(
    CANCEL_TIMEOUT_MS,
    async (signal) => json(await apiFetch(`${API_BASE}/cancel`, { method: 'POST', signal })),
  ),
  recheckLighting: async (): Promise<GeometryStatus> => json(await apiFetch(`${API_BASE}/recheck-lighting`, { method: 'POST' })),
  layout: async (): Promise<GeometryLayout> => json(await apiFetch(`${API_BASE}/layout`)),
  // 自己读 detail:共享的 json() 失败时只给状态码,而屏上要靠 detail 分辨「找不到外框」与其它失败。
  relocate: async (): Promise<GeometryStatus> => {
    const res = await apiFetch(`${API_BASE}/relocate`, { method: 'POST' });
    if (!res.ok) {
      const detail = await res.json().then((b) => (typeof b?.detail === 'string' ? b.detail : null)).catch(() => null);
      throw new Error(`geometry relocate failed ${res.status}${detail ? `: ${detail}` : ''}`);
    }
    return res.json();
  },
};
