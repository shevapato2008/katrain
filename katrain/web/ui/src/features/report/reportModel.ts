import {
  isActiveReportStatus,
  type ReportTaskMove,
  type ReportTaskSummary,
  type ReportType,
} from '../../api/reportApi';
import type { CreateUserGameParams } from '../../api/userGamesApi';
import type { KifuAlbumSummary } from '../../types/kifu';
import type { MoveAnalysis } from '../../types/live';

export interface LocalReportImportPayload {
  title?: string;
  sgfContent: string;
  boardSize: number;
  rules: string;
  komi: number;
  moveCount: number;
  playerBlack?: string;
  playerWhite?: string;
  blackRank?: string;
  whiteRank?: string;
  /** `RE[]`。棋谱库那条(`toLibraryUserGameParams`)一直在传,本地导入这条以前漏了。 */
  result?: string;
}

export interface ReportGameStatus {
  activeNormal?: ReportTaskSummary;
  activeDeep?: ReportTaskSummary;
  completedNormal?: ReportTaskSummary;
  completedDeep?: ReportTaskSummary;
  olderReadableNormal?: ReportTaskSummary;
  olderReadableDeep?: ReportTaskSummary;
  failedNormal?: ReportTaskSummary;
  failedDeep?: ReportTaskSummary;
}

export interface ReportTierPresentation {
  tier: ReportType;
  task?: ReportTaskSummary;
  status: 'missing' | 'pending' | 'running' | 'completed' | 'failed';
  analyzed: number;
  total: number;
  percent: number;
  viewable: boolean;
}

/** One tier never borrows another tier's completion or frontier. */
export function presentReportTier(
  state: ReportGameStatus,
  tier: ReportType,
  moveCount: number,
): ReportTierPresentation {
  const task = tier === 'normal'
    ? state.activeNormal ?? state.completedNormal ?? state.failedNormal
    : state.activeDeep ?? state.completedDeep ?? state.failedDeep;
  const total = Math.max(0, task && task.total_moves > 0 ? task.total_moves : moveCount);
  const analyzed = Math.max(0, Math.min(total, task?.analyzed_moves ?? 0));
  const status = task ? (isActiveReportTask(task) ? task.status === 'running' ? 'running' : 'pending'
    : task.status === 'completed' ? 'completed' : 'failed') : 'missing';
  const percent = total > 0 ? Math.round(analyzed / total * 100) : 0;
  return { tier, task, status, analyzed, total, percent, viewable: status === 'completed' };
}

function isKnownReadableCompletion(task: ReportTaskSummary | undefined): task is ReportTaskSummary & { status: 'completed' } {
  if (!task || task.status !== 'completed' || task.id <= 0) return false;
  const authorizationId = task.authorization_operation_id ?? task.operation_id;
  if (task.billing_version == null && authorizationId == null && task.operation_status == null) return true;
  return authorizationId != null && authorizationId === task.operation_id && task.operation_status === 'committed';
}

type ReportTierAction =
  | { kind: 'view' | 'retry'; taskId: number }
  | { kind: 'working' | 'generate' };

export function reportTierAction(state: ReportGameStatus, tier: ReportType): ReportTierAction {
  const active = tier === 'normal' ? state.activeNormal : state.activeDeep;
  const completed = tier === 'normal' ? state.completedNormal : state.completedDeep;
  if (isActiveReportTask(active)) {
    // Viewing the latest terminal task can settle a paid report. During a new
    // attempt only offer a historical result whose authorization is already committed.
    const older = tier === 'normal' ? state.olderReadableNormal : state.olderReadableDeep;
    const readable = isKnownReadableCompletion(completed) ? completed : older;
    return readable ? { kind: 'view', taskId: readable.id } : { kind: 'working' };
  }
  if (completed) return { kind: 'view', taskId: completed.id };
  const failed = tier === 'normal' ? state.failedNormal : state.failedDeep;
  return failed ? { kind: 'retry', taskId: failed.id } : { kind: 'generate' };
}

function newestTaskFirst(left: ReportTaskSummary, right: ReportTaskSummary): number {
  // Optimistic IDs decrease, while server IDs increase.
  if (left.id < 0 && right.id < 0) return left.id - right.id;
  if (left.id < 0) return -1;
  if (right.id < 0) return 1;
  return right.id - left.id;
}

function activeTaskFirst(left: ReportTaskSummary, right: ReportTaskSummary): number {
  const runningOrder = Number(right.status === 'running') - Number(left.status === 'running');
  const leftStarted = Date.parse(left.started_at ?? '') || 0;
  const rightStarted = Date.parse(right.started_at ?? '') || 0;
  return runningOrder || rightStarted - leftStarted || newestTaskFirst(left, right);
}

export function presentActiveReport(
  state: ReportGameStatus,
  moveCount: number,
): ReportTierPresentation | undefined {
  const active = [state.activeNormal, state.activeDeep].filter(isActiveReportTask).sort(activeTaskFirst)[0];
  return active ? presentReportTier(state, active.report_type, moveCount) : undefined;
}

type Translate = (key: string, fallback?: string) => string;

export function reportCardProgressLabel(
  report: ReportTierPresentation,
  t: Translate,
  surface: 'kiosk' | 'galaxy' = 'galaxy',
): string {
  const kiosk = surface === 'kiosk';
  const tier = report.tier === 'deep'
    ? t('report:tier_deep', kiosk ? '深度报告' : 'Advanced report')
    : t('report:tier_normal', kiosk ? '普通报告' : 'Normal report');
  const status = report.status === 'running'
    ? t('report:card_analyzing', kiosk ? '正在分析{a}/{b}' : 'Analyzing {a}/{b}')
      .replace('{a}', String(report.analyzed)).replace('{b}', String(report.total))
    : t('report:queuing', 'Queued');
  return `${tier} ${status}`;
}

export type ReportStatesByGame = Record<string, ReportGameStatus>;

export interface OptimisticReportTask extends ReportTaskSummary {
  baseline_server_task_ids?: readonly number[];
}

export function isActiveReportTask(task: ReportTaskSummary | undefined): task is ReportTaskSummary & { status: 'authorizing' | 'pending' | 'running' } {
  return task !== undefined && isActiveReportStatus(task.status);
}

export function createOptimisticReportTask(
  gameId: string,
  reportType: ReportType,
  moveCount: number,
  optimisticId: number,
  baselineServerTaskIds?: readonly number[],
): OptimisticReportTask {
  const task: OptimisticReportTask = {
    id: optimisticId,
    user_game_id: gameId,
    status: 'pending',
    report_type: reportType,
    total_moves: moveCount,
    analyzed_moves: 0,
    requested_visits: reportType === 'deep' ? 2000 : 500,
    // 乐观任务是还没到过后端的一行 —— 它按定义没有开始时间,更没有完成时间。
    started_at: null,
    completed_at: null,
  };
  if (baselineServerTaskIds !== undefined) {
    task.baseline_server_task_ids = [...baselineServerTaskIds];
  }
  return task;
}

export function reconcileReportTasks(
  serverTasks: ReportTaskSummary[],
  optimisticTasks: OptimisticReportTask[],
): ReportTaskSummary[] {
  const consumedServerTaskIds = new Set<number>();
  const consumedOptimisticTaskIds = new Set<number>();

  // Match mutations FIFO. A server row can acknowledge only one optimistic request,
  // while the original optimistic ordering remains intact in the returned list.
  const oldestOptimisticFirst = [...optimisticTasks].sort((left, right) => right.id - left.id);
  for (const optimisticTask of oldestOptimisticFirst) {
    const baselineIds = optimisticTask.baseline_server_task_ids === undefined
      ? null
      : new Set(optimisticTask.baseline_server_task_ids);
    const counterpart = [...serverTasks]
      .sort((left, right) => left.id - right.id)
      .find((serverTask) => (
        !consumedServerTaskIds.has(serverTask.id)
        && serverTask.user_game_id === optimisticTask.user_game_id
        && serverTask.report_type === optimisticTask.report_type
        && (baselineIds ? !baselineIds.has(serverTask.id) : isActiveReportTask(serverTask))
      ));
    if (counterpart) {
      consumedServerTaskIds.add(counterpart.id);
      consumedOptimisticTaskIds.add(optimisticTask.id);
    }
  }

  const remainingOptimisticTasks = optimisticTasks.filter(
    (optimisticTask) => !consumedOptimisticTaskIds.has(optimisticTask.id),
  );
  return [...remainingOptimisticTasks, ...serverTasks];
}

export function buildReportStatesByGame(tasks: ReportTaskSummary[]): ReportStatesByGame {
  const states: ReportStatesByGame = {};
  const newestFirst = [...tasks].sort(newestTaskFirst);

  for (const task of newestFirst) {
    const state = states[task.user_game_id] ?? {};
    const isDeep = task.report_type === 'deep';

    if (task.status === 'completed') {
      const key = isDeep ? 'completedDeep' : 'completedNormal';
      const olderKey = isDeep ? 'olderReadableDeep' : 'olderReadableNormal';
      const newest = state[key];
      if (!newest) state[key] = task;
      else if (!state[olderKey] && !isKnownReadableCompletion(newest) && isKnownReadableCompletion(task)) {
        state[olderKey] = task;
      }
    } else if (task.status === 'failed') {
      if (isDeep) state.failedDeep ??= task;
      else state.failedNormal ??= task;
    } else if (isActiveReportTask(task)) {
      const key = isDeep ? 'activeDeep' : 'activeNormal';
      const previous = state[key];
      if (!previous || activeTaskFirst(task, previous) < 0) state[key] = task;
    }

    states[task.user_game_id] = state;
  }

  return states;
}

export function toLocalUserGameParams(payload: LocalReportImportPayload): CreateUserGameParams {
  return {
    sgf_content: payload.sgfContent,
    source: 'import',
    title: payload.title,
    player_black: payload.playerBlack,
    player_white: payload.playerWhite,
    black_rank: payload.blackRank,
    white_rank: payload.whiteRank,
    result: payload.result,
    board_size: payload.boardSize,
    rules: payload.rules,
    komi: payload.komi,
    move_count: payload.moveCount,
    category: 'game',
  };
}

export function toLibraryUserGameParams(
  album: KifuAlbumSummary,
  sgfContent: string,
): CreateUserGameParams {
  return {
    sgf_content: sgfContent,
    source: 'kifu_library',
    title: album.event || `${album.player_black} vs ${album.player_white}`,
    player_black: album.player_black,
    player_white: album.player_white,
    black_rank: album.black_rank || undefined,
    white_rank: album.white_rank || undefined,
    result: album.result || undefined,
    board_size: album.board_size,
    rules: album.rules || 'chinese',
    komi: album.komi ?? 7.5,
    move_count: album.move_count,
    category: 'game',
    event: album.event || undefined,
    round_name: album.round_name || undefined,
    game_date: album.date_played || undefined,
  };
}

export function toMoveAnalysisMap(
  reportMoves: ReportTaskMove[],
  userGameId: string,
): Record<number, MoveAnalysis> {
  const analysisByMove: Record<number, MoveAnalysis> = {};

  for (const move of reportMoves) {
    if (move.winrate == null || move.score_lead == null) continue;
    const deltaScore = move.delta_score ?? 0;
    analysisByMove[move.move_number] = {
      match_id: userGameId,
      move_number: move.move_number,
      move: move.actual_move,
      player: move.actual_player,
      winrate: move.winrate,
      score_lead: move.score_lead,
      top_moves: move.top_moves ?? [],
      ownership: move.ownership,
      // 这三个布尔量只为不破坏旧消费者而保留。判级已经移到服务端
      // （阈值真源 katrain/core/move_grade.yaml），新代码请读 grade。
      // 注意 is_brilliant 建在 delta_score 这根单边轴上，实测它基本只在
      // 搜索噪声上触发 —— 别再往它上面加功能。
      is_brilliant: deltaScore >= 2,
      is_mistake: deltaScore <= -3,
      is_questionable: deltaScore <= -1.5,
      delta_score: deltaScore,
      delta_winrate: move.delta_winrate ?? 0,
      grade: move.grade ?? null,
      points_lost: move.points_lost ?? null,
      is_top_move: move.is_top_move ?? null,
      top_prior: move.top_prior ?? null,
      brilliance: move.brilliance ?? null,
    };
  }

  return analysisByMove;
}

export function nextReportCursor(
  previousCursor: number,
  previousFrontier: number,
  nextFrontier: number,
): number {
  if (previousCursor === previousFrontier) return nextFrontier;
  return Math.min(previousCursor, nextFrontier);
}
