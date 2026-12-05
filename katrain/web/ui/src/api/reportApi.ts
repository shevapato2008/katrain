import type { TopMove } from '../types/live';
import { apiFetch } from '../utils/apiBase';

export type ReportType = 'normal' | 'deep';
export type KnownReportStatus = 'authorizing' | 'pending' | 'running' | 'completed' | 'failed';
export type ReportStatus = KnownReportStatus | (string & Record<never, never>);

export const isActiveReportStatus = (status: string): status is 'authorizing' | 'pending' | 'running' =>
  status === 'authorizing' || status === 'pending' || status === 'running';

export const isTerminalReportStatus = (status: string): status is 'completed' | 'failed' =>
  status === 'completed' || status === 'failed';

export interface ReportQueueSummary {
  pending: number;
  running: number;
  completed: number;
  failed: number;
}

export interface ReportTaskSummary {
  operation_id?: number | null;
  authorization_operation_id?: number | null;
  operation_status?: string | null;
  source?: string | null;
  wallet_credits?: number;
  wallet_display_points?: string;
  billing_version?: string | null;
  id: number;
  user_game_id: string;
  status: ReportStatus;
  report_type: ReportType;
  total_moves: number;
  analyzed_moves: number;
  requested_visits: number;
  /**
   * ISO 8601,没开跑 / 没跑完时是 `null`。**权威在后端**(cron 落库,`endpoints/reports.py`)。
   *
   * `started_at` 说的是**这一轮尝试**什么时候开始的,不是这一行什么时候建的:cron 认领时
   * 用 `started_at or now()` 盖章,所以一轮里的自动重试沿用第一次的章;`/retry` 会把它清掉,
   * 下次认领重新盖。`completed_at` 只在成功时写、每条回队列的路都会清它 ——
   * 于是这一对要么是一段跑完的时间,要么什么都不是,**不会是上一轮剩下的半截**。
   *
   * 算耗时用 `completed_at − started_at`:两个值出自同一列,SQLite 上都不带时区、
   * PG 上都带,差值两边都对(只有要**绝对时刻**时才需要关心是哪一种)。
   */
  started_at: string | null;
  completed_at: string | null;
}

export interface ReportTaskMove {
  id: number;
  task_id: number;
  move_number: number;
  status: string | null;
  winrate: number | null;
  score_lead: number | null;
  visits: number | null;
  top_moves: TopMove[] | null;
  ownership: number[][] | null;
  actual_move: string | null;
  actual_player: string | null;
  delta_score: number | null;
  delta_winrate: number | null;
  // 着手评价（服务端算好；阈值真源是 katrain/core/move_grade.yaml）。
  // grade 为 null / "unrated" = 这手没有被评级，前端要显示成「未评级」而不是「没问题」。
  grade: string | null;
  points_lost: number | null;
  points_lost_source: string | null;
  is_top_move: boolean | null;
  top_prior: number | null;
  brilliance: number | null;
  root_visits: number | null;
}

/**
 * **凭据可以是 `null`，那不代表没登录。**
 *
 * 严格盒端 SSO(`VITE_BOX_SSO_STRICT`)里 JS 永远拿不到 token —— 身份在 HttpOnly
 * `sb_go_token` cookie 里，同源请求由浏览器自动带上。所以这里只在**真有** token 时
 * 才打 Authorization 头，没有就把认证交给 cookie。
 *
 * ⚠️ 「该不该发这个请求」是调用方按 `isAuthenticated` 判的，**不是按有没有 token**。
 * 拿 `!token` 当「未登录」用，在盒子上等于把每一个已登录用户都当成未登录
 * (实测：复盘列表因此恒显示「本机 0 局」，而接口本身 200、云端有 21 局)。
 */
async function authFetch<T>(path: string, token: string | null | undefined, options?: RequestInit): Promise<T> {
  const response = await apiFetch(path, {
    ...options,
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { 'Authorization': `Bearer ${token}` } : {}),
      ...(options?.headers || {}),
    },
  });
  if (!response.ok) {
    const body = await response.text();
    // `status` / `body` 挂在错误上,给 `utils/requestFailure.ts` 分「连不上 / 找不到 / 积分不足」;
    // message 保持原句 —— galaxy 屏上与既有单测都认这一句。
    throw Object.assign(new Error(`Request failed ${response.status}: ${body}`), { status: response.status, body });
  }
  return response.json();
}

export const ReportsAPI = {
  list: (token: string | null | undefined): Promise<ReportTaskSummary[]> => {
    return authFetch('/api/v1/reports/', token);
  },

  summary: (token: string | null | undefined): Promise<ReportQueueSummary> => {
    return authFetch('/api/v1/reports/summary', token);
  },

  get: (token: string | null | undefined, taskId: number): Promise<ReportTaskSummary> => {
    return authFetch(`/api/v1/reports/${taskId}`, token);
  },

  create: (
    token: string | null | undefined,
    params: { user_game_id: string; report_type?: ReportType; force?: boolean; quote_token?: string; idempotency_key?: string },
  ): Promise<ReportTaskSummary> => {
    return authFetch('/api/v1/reports/', token, {
      method: 'POST',
      body: JSON.stringify(params),
    });
  },

  retry: (token: string | null | undefined, taskId: number, authorization?: { quote_token: string; idempotency_key: string }): Promise<ReportTaskSummary> => {
    return authFetch(`/api/v1/reports/${taskId}/retry`, token, { method: 'POST', ...(authorization ? { body: JSON.stringify(authorization) } : {}) });
  },

  getMoves: (token: string | null | undefined, taskId: number): Promise<ReportTaskMove[]> => {
    return authFetch(`/api/v1/reports/${taskId}/moves`, token);
  },
};
