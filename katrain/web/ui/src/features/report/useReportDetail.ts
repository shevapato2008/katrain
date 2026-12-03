import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';

import {
  ReportsAPI,
  isActiveReportStatus,
  type ReportTaskMove,
  type ReportTaskSummary,
} from '../../api/reportApi';
import { UserGamesAPI, type UserGameDetail } from '../../api/userGamesApi';
import type { MoveAnalysis } from '../../types/live';
import { nextReportCursor, toMoveAnalysisMap } from './reportModel';
import { cacheBackedReadFailureKind, requestFailureKind, type RequestFailureKind } from '../../utils/requestFailure';

const POLL_INTERVAL_MS = 2000;
const INVALID_TASK_ID_ERROR = 'Invalid report task ID';

export interface UseReportDetailOptions {
  followFrontierRef?: { current: boolean };
}

export interface UseReportDetailResult {
  task: ReportTaskSummary | null;
  game: UserGameDetail | null;
  moves: ReportTaskMove[];
  analysisByMove: Record<number, MoveAnalysis>;
  currentMove: number;
  setCurrentMove: (move: number) => void;
  loading: boolean;
  error: string | null;
  /**
   * 这条错属于哪一类(`utils/requestFailure.ts`)。**屏上说什么由调用方按它定** ——
   * `error` 是原文,盒上断网时是 `Request failed 503: {"detail":…}`,不能直接上屏。
   */
  errorKind: RequestFailureKind | null;
  refresh: () => Promise<void>;
}

function parseTaskId(taskId: string | number | null | undefined): number | null {
  if (typeof taskId === 'number') {
    return Number.isSafeInteger(taskId) && taskId > 0 ? taskId : null;
  }
  if (typeof taskId !== 'string' || !/^\d+$/.test(taskId)) return null;
  const parsed = Number(taskId);
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
}

interface Failure {
  message: string;
  kind: RequestFailureKind;
}

/** 非法 task id 在屏上就是「没有这份报告」。 */
const INVALID_TASK_FAILURE: Failure = { message: INVALID_TASK_ID_ERROR, kind: 'not_found' };

function failureOf(error: unknown, classify: (error: unknown) => RequestFailureKind = requestFailureKind): Failure {
  return {
    message: error instanceof Error ? error.message : 'Failed to load report',
    kind: classify(error),
  };
}

function nextAvailableCursor(
  previousCursor: number,
  previousFrontier: number,
  analysisByMove: Record<number, MoveAnalysis>,
  analyzedMoves: number,
): { cursor: number; frontier: number } {
  const availableMoves = Object.keys(analysisByMove)
    .map(Number)
    .filter((moveNumber) => (
      Number.isSafeInteger(moveNumber)
      && moveNumber >= 0
      && moveNumber <= analyzedMoves
    ))
    .sort((left, right) => left - right);
  const frontier = availableMoves.at(-1) ?? 0;
  const requestedCursor = nextReportCursor(previousCursor, previousFrontier, frontier);
  const cursor = availableMoves.includes(requestedCursor)
    ? requestedCursor
    : [...availableMoves].reverse().find((moveNumber) => moveNumber <= requestedCursor)
      ?? availableMoves[0]
      ?? 0;
  return { cursor, frontier };
}

export function useReportDetail(
  token: string | null | undefined,
  taskId: string | number | null | undefined,
  /**
   * 认证就绪与否 —— **由调用方按 `isAuthenticated` 传，不能从 `token` 推**。
   * 严格盒端 SSO 里 `token` 恒为 `null` 而人是登录的(凭据在 HttpOnly cookie 里)，
   * 原来这里的 `!token` 闸会让**屏 20 报告详情主加载在盒上一次都不跑**。
   * `token` 只剩身份键这一个用途。
   */
  enabled: boolean,
  options?: UseReportDetailOptions,
): UseReportDetailResult {
  const parsedTaskId = useMemo(() => parseTaskId(taskId), [taskId]);
  const currentTokenRef = useRef(token);
  const currentTaskIdRef = useRef(parsedTaskId);
  const followFrontierRef = useRef(options?.followFrontierRef);
  currentTokenRef.current = token;
  currentTaskIdRef.current = parsedTaskId;
  useLayoutEffect(() => {
    followFrontierRef.current = options?.followFrontierRef;
  });

  const [task, setTask] = useState<ReportTaskSummary | null>(null);
  const [game, setGame] = useState<UserGameDetail | null>(null);
  const [moves, setMoves] = useState<ReportTaskMove[]>([]);
  const [currentMove, setCurrentMoveState] = useState(0);
  const currentMoveRef = useRef(0);
  const setCurrentMove = useCallback((move: number) => {
    currentMoveRef.current = move;
    setCurrentMoveState(move);
  }, []);
  const [loading, setLoading] = useState(Boolean(enabled && parsedTaskId));
  const [failure, setFailure] = useState<Failure | null>(
    enabled && parsedTaskId === null ? INVALID_TASK_FAILURE : null,
  );
  const frontierRef = useRef(0);
  const lifecycleGenerationRef = useRef(0);
  const activeRefreshRef = useRef<{
    token: string | null | undefined;
    taskId: number;
    lifecycleGeneration: number;
    promise: Promise<void>;
  } | null>(null);

  const isCurrentLifecycle = useCallback(
    (lifecycleGeneration: number, requestToken: string | null | undefined, requestTaskId: number) => (
      lifecycleGenerationRef.current === lifecycleGeneration
      && currentTokenRef.current === requestToken
      && currentTaskIdRef.current === requestTaskId
    ),
    [],
  );

  const refresh = useCallback(async () => {
    if (!enabled || parsedTaskId === null) return;
    if (currentTokenRef.current !== token || currentTaskIdRef.current !== parsedTaskId) return;

    const lifecycleGeneration = lifecycleGenerationRef.current;
    const activeRefresh = activeRefreshRef.current;
    if (
      // 不能写 `activeRefresh?.token === token` —— token 可为 undefined 时，
      // activeRefresh 为 null 那一支会**判真**，下一行当场 TypeError。
      activeRefresh !== null
      && activeRefresh.token === token
      && activeRefresh.taskId === parsedTaskId
      && activeRefresh.lifecycleGeneration === lifecycleGeneration
    ) return activeRefresh.promise;

    const request = (async () => {
      // 对局那一路(GET /user-games/{id})盒上云端失败会退本机缓存,缓存没有也回 404 ——
      // 那条 404 证明不了「没有」,分类时要降级(见 `cacheBackedReadFailureKind`)。
      let gameReadFailed = false;
      try {
        const nextTask = await ReportsAPI.get(token, parsedTaskId);
        if (!isCurrentLifecycle(lifecycleGeneration, token, parsedTaskId)) return;

        const [movesResult, gameResult] = await Promise.allSettled([
          ReportsAPI.getMoves(token, parsedTaskId),
          UserGamesAPI.get(token, nextTask.user_game_id),
        ]);
        if (!isCurrentLifecycle(lifecycleGeneration, token, parsedTaskId)) return;
        if (movesResult.status === 'rejected') throw movesResult.reason;
        if (gameResult.status === 'rejected') {
          gameReadFailed = true;
          throw gameResult.reason;
        }
        const nextMoves = movesResult.value;
        const nextGame = gameResult.value;

        const previousFrontier = frontierRef.current;
        const nextAnalysisByMove = toMoveAnalysisMap(nextMoves, nextTask.user_game_id);
        const { cursor: nextCursor, frontier: nextFrontier } = nextAvailableCursor(
          currentMoveRef.current,
          previousFrontier,
          nextAnalysisByMove,
          nextTask.analyzed_moves,
        );
        frontierRef.current = nextFrontier;
        setTask(nextTask);
        setMoves(nextMoves);
        setGame(nextGame);
        if (followFrontierRef.current?.current !== false) setCurrentMove(nextCursor);
        setFailure(null);
      } catch (refreshError) {
        if (!isCurrentLifecycle(lifecycleGeneration, token, parsedTaskId)) return;
        setFailure(failureOf(refreshError, gameReadFailed ? cacheBackedReadFailureKind : requestFailureKind));
      } finally {
        if (isCurrentLifecycle(lifecycleGeneration, token, parsedTaskId)) setLoading(false);
      }
    })();

    const activeEntry = {
      token,
      taskId: parsedTaskId,
      lifecycleGeneration,
      promise: request,
    };
    const trackedRequest = request.finally(() => {
      if (activeRefreshRef.current === activeEntry) activeRefreshRef.current = null;
    });
    activeEntry.promise = trackedRequest;
    activeRefreshRef.current = activeEntry;
    return trackedRequest;
  }, [enabled, isCurrentLifecycle, parsedTaskId, setCurrentMove, token]);

  useEffect(() => {
    const lifecycleGeneration = lifecycleGenerationRef;
    ++lifecycleGenerationRef.current;
    setTask(null);
    setGame(null);
    setMoves([]);
    setCurrentMove(0);
    frontierRef.current = 0;
    setLoading(Boolean(enabled && parsedTaskId));
    setFailure(enabled && parsedTaskId === null ? INVALID_TASK_FAILURE : null);
    if (enabled && parsedTaskId !== null) void refresh();

    return () => {
      ++lifecycleGeneration.current;
    };
  }, [enabled, parsedTaskId, refresh, setCurrentMove, token]);

  useEffect(() => {
    if (!enabled || parsedTaskId === null || !task || !isActiveReportStatus(task.status)) return;
    let cancelled = false;
    let timer: number | undefined;

    const schedule = () => {
      timer = window.setTimeout(async () => {
        timer = undefined;
        await refresh();
        if (!cancelled) schedule();
      }, POLL_INTERVAL_MS);
    };
    schedule();

    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [enabled, parsedTaskId, refresh, task, token]);

  const analysisByMove = useMemo(
    () => toMoveAnalysisMap(moves, task?.user_game_id ?? ''),
    [moves, task?.user_game_id],
  );

  return {
    task,
    game,
    moves,
    analysisByMove,
    currentMove,
    setCurrentMove,
    loading,
    error: failure?.message ?? null,
    errorKind: failure?.kind ?? null,
    refresh,
  };
}
