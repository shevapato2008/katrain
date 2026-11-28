import { describe, expect, it } from 'vitest';

import type { ReportTaskMove, ReportTaskSummary } from '../../api/reportApi';
import type { KifuAlbumSummary } from '../../types/kifu';
import {
  buildReportStatesByGame,
  presentReportTier,
  createOptimisticReportTask,
  isActiveReportTask,
  nextReportCursor,
  reconcileReportTasks,
  toLibraryUserGameParams,
  toLocalUserGameParams,
  toMoveAnalysisMap,
} from './reportModel';

const task = (overrides: Partial<ReportTaskSummary> = {}): ReportTaskSummary => ({
  id: 1,
  user_game_id: 'game-1',
  status: 'pending',
  report_type: 'normal',
  total_moves: 120,
  analyzed_moves: 0,
  requested_visits: 500,
  started_at: null,
  completed_at: null,
  ...overrides,
});

const reportMove = (overrides: Partial<ReportTaskMove> = {}): ReportTaskMove => ({
  id: 1,
  task_id: 8,
  move_number: 1,
  status: 'completed',
  winrate: 0.52,
  score_lead: 1.4,
  visits: 500,
  top_moves: [],
  ownership: null,
  actual_move: 'Q16',
  actual_player: 'B',
  delta_score: 0,
  delta_winrate: 0,
  grade: null,
  points_lost: null,
  points_lost_source: null,
  is_top_move: null,
  top_prior: null,
  brilliance: null,
  root_visits: 500,
  ...overrides,
});

describe('report task state', () => {
  it.each([
    ['pending', true],
    ['running', true],
    ['completed', false],
    ['failed', false],
    ['cancelling', false],
  ])('classifies %s tasks as active=%s', (status, expected) => {
    expect(isActiveReportTask(task({ status }))).toBe(expected);
  });

  it.each([
    ['normal', 500],
    ['deep', 2000],
  ] as const)('creates deterministic %s optimistic tasks', (reportType, requestedVisits) => {
    expect(createOptimisticReportTask('game-9', reportType, 0, -42)).toEqual({
      id: -42,
      user_game_id: 'game-9',
      status: 'pending',
      report_type: reportType,
      total_moves: 0,
      analyzed_moves: 0,
      requested_visits: requestedVisits,
      // 乐观任务还没到过后端 —— 两个章按定义都还没有。
      started_at: null,
      completed_at: null,
    });
  });

  it('records the server task ids known when an optimistic mutation begins', () => {
    expect(createOptimisticReportTask('game-9', 'normal', 120, -43, [11, 14]))
      .toMatchObject({ baseline_server_task_ids: [11, 14] });
  });

  it('removes an optimistic task when a real task for the same game and type arrives', () => {
    const optimisticNormal = task({ id: -1 });
    const optimisticDeep = task({ id: -2, report_type: 'deep', requested_visits: 2000 });
    const realNormal = task({ id: 14, status: 'running' });

    expect(reconcileReportTasks([realNormal], [optimisticNormal, optimisticDeep])).toEqual([
      optimisticDeep,
      realNormal,
    ]);
  });

  it.each(['failed', 'completed'] as const)(
    'keeps a new optimistic task when only a historical %s task has the same game and type',
    (status) => {
      const optimistic = createOptimisticReportTask('game-1', 'normal', 120, -20, [14]);
      const historical = task({ id: 14, status });

      expect(reconcileReportTasks([historical], [optimistic])).toEqual([optimistic, historical]);
    },
  );

  it.each(['failed', 'completed'] as const)(
    'removes an optimistic task when a newly observed matching task is already %s',
    (status) => {
      const optimistic = createOptimisticReportTask('game-1', 'normal', 120, -20, [10]);
      const newlyObserved = task({ id: 14, status });

      expect(reconcileReportTasks([newlyObserved], [optimistic])).toEqual([newlyObserved]);
    },
  );

  it('keeps optimistic tasks for unrelated games and report types', () => {
    const optimistic = task({ id: -1, user_game_id: 'game-2' });
    const server = task({ id: 9, report_type: 'deep' });

    expect(reconcileReportTasks([server], [optimistic])).toEqual([optimistic, server]);
  });

  it('consumes at most one same-key optimistic mutation per newly observed server task', () => {
    const older = createOptimisticReportTask('game-1', 'normal', 120, -1, [9]);
    const newer = createOptimisticReportTask('game-1', 'normal', 120, -2, [9]);
    const historical = task({ id: 9, status: 'completed' });
    const newlyObserved = task({ id: 10, status: 'running' });

    expect(reconcileReportTasks([historical, newlyObserved], [newer, older])).toEqual([
      newer,
      historical,
      newlyObserved,
    ]);
  });

  it('uses the newest task for each type and state while keeping normal and deep independent', () => {
    const tasks = [
      task({ id: 2, status: 'completed' }),
      task({ id: 8, status: 'completed' }),
      task({ id: 6, status: 'failed', report_type: 'deep' }),
      task({ id: 9, status: 'failed', report_type: 'deep' }),
      task({ id: 4, status: 'pending' }),
      task({ id: 7, status: 'running' }),
      task({ id: 5, status: 'running', report_type: 'deep' }),
    ];

    expect(buildReportStatesByGame(tasks)).toEqual({
      'game-1': {
        activeNormal: tasks[5],
        activeDeep: tasks[6],
        completedNormal: tasks[1],
        failedDeep: tasks[3],
      },
    });
  });

  it('uses the more-negative optimistic id as newer and prefers running over pending', () => {
    const olderOptimistic = task({ id: -100 });
    const newerOptimistic = task({ id: -200 });
    const serverTask = task({ id: 99, status: 'running' });

    expect(buildReportStatesByGame([olderOptimistic, newerOptimistic])['game-1'].activeNormal).toEqual(newerOptimistic);
    expect(buildReportStatesByGame([olderOptimistic, serverTask, newerOptimistic])['game-1'].activeNormal).toEqual(serverTask);
  });
});

describe('user game import mapping', () => {
  it('maps a local SGF import to shared user-game parameters', () => {
    expect(toLocalUserGameParams({
      title: 'Local game',
      sgfContent: '(;GM[1])',
      boardSize: 19,
      rules: 'japanese',
      komi: 6.5,
      moveCount: 0,
      playerBlack: 'Black',
      playerWhite: 'White',
      blackRank: '1d',
      whiteRank: '2d',
    })).toEqual({
      sgf_content: '(;GM[1])',
      source: 'import',
      title: 'Local game',
      player_black: 'Black',
      player_white: 'White',
      black_rank: '1d',
      white_rank: '2d',
      board_size: 19,
      rules: 'japanese',
      komi: 6.5,
      move_count: 0,
      category: 'game',
    });
  });

  it('maps a library SGF and preserves valid zero values', () => {
    const album: KifuAlbumSummary = {
      id: 3,
      player_black: 'Black',
      player_white: 'White',
      black_rank: null,
      white_rank: null,
      event: null,
      result: null,
      rules: null,
      date_played: null,
      komi: 0,
      handicap: 0,
      board_size: 9,
      round_name: null,
      move_count: 0,
    };

    expect(toLibraryUserGameParams(album, '(;SZ[9])')).toEqual({
      sgf_content: '(;SZ[9])',
      source: 'kifu_library',
      title: 'Black vs White',
      player_black: 'Black',
      player_white: 'White',
      black_rank: undefined,
      white_rank: undefined,
      result: undefined,
      board_size: 9,
      rules: 'chinese',
      komi: 0,
      move_count: 0,
      category: 'game',
      event: undefined,
      round_name: undefined,
      game_date: undefined,
    });
  });
});

describe('report move analysis mapping', () => {
  it('maps complete analysis rows and preserves zero deltas', () => {
    expect(toMoveAnalysisMap([reportMove()], 'game-7')).toEqual({
      1: {
        match_id: 'game-7',
        move_number: 1,
        move: 'Q16',
        player: 'B',
        winrate: 0.52,
        score_lead: 1.4,
        top_moves: [],
        ownership: null,
        is_brilliant: false,
        is_mistake: false,
        is_questionable: false,
        delta_score: 0,
        delta_winrate: 0,
        // 服务端下发的七档评价（阈值真源 katrain/core/move_grade.yaml）。
        // 这一行的 fixture 没带评级，所以全是 null —— 前端必须把它当「未评级」，
        // 而不是当「没问题」。
        grade: null,
        points_lost: null,
        is_top_move: null,
        top_prior: null,
        brilliance: null,
      },
    });
  });

  it.each([
    ['winrate', { winrate: null }],
    ['score lead', { score_lead: null }],
  ])('skips rows with null %s', (_label, overrides) => {
    expect(toMoveAnalysisMap([reportMove(overrides)], 'game-7')).toEqual({});
  });

  it('passes the server grade through untouched', () => {
    const graded = reportMove({
      move_number: 9,
      grade: 'brilliant',
      points_lost: 0,
      is_top_move: true,
      top_prior: 0.02,
      brilliance: 3,
    });
    expect(toMoveAnalysisMap([graded], 'game-7')[9]).toMatchObject({
      grade: 'brilliant',
      points_lost: 0,
      is_top_move: true,
      top_prior: 0.02,
      brilliance: 3,
    });
  });

  it('defaults nullable values and derives move classifications', () => {
    const brilliant = reportMove({ move_number: 2, top_moves: null, delta_score: 2, delta_winrate: null });
    const mistake = reportMove({ move_number: 3, delta_score: -3 });
    const questionable = reportMove({ move_number: 4, delta_score: -1.5 });

    const result = toMoveAnalysisMap([brilliant, mistake, questionable], 'game-7');

    expect(result[2]).toMatchObject({ top_moves: [], delta_winrate: 0, is_brilliant: true });
    expect(result[3]).toMatchObject({ is_mistake: true, is_questionable: true });
    expect(result[4]).toMatchObject({ is_mistake: false, is_questionable: true });
  });
});

describe('report cursor updates', () => {
  it.each([
    [12, 20, 24, 12],
    [20, 20, 24, 24],
    [30, 30, 12, 12],
    [30, 40, 12, 12],
    [4, 4, 0, 0],
  ])('maps cursor %i at frontier %i with next frontier %i to %i', (
    previousCursor,
    previousFrontier,
    nextFrontier,
    expected,
  ) => {
    expect(nextReportCursor(previousCursor, previousFrontier, nextFrontier)).toBe(expected);
  });
});


describe('independent report tier presentation', () => {
  it('keeps ordinary completion alongside advanced running', () => {
    const state = buildReportStatesByGame([
      task({ id: 8, status: 'completed', analyzed_moves: 120 }),
      task({ id: 9, report_type: 'deep', status: 'running', analyzed_moves: 53 }),
    ])['game-1'];
    expect(presentReportTier(state, 'normal', 120)).toMatchObject({ status: 'completed', percent: 100, viewable: true });
    expect(presentReportTier(state, 'deep', 120)).toMatchObject({ status: 'running', analyzed: 53, percent: 44, viewable: false });
  });

  it('prefers each active task over the same tier previous completion, including running 100%', () => {
    const state = buildReportStatesByGame([
      task({ id: 2, status: 'completed', analyzed_moves: 120 }),
      task({ id: 3, status: 'running', analyzed_moves: 120 }),
      task({ id: 4, report_type: 'deep', status: 'running', analyzed_moves: 60 }),
    ])['game-1'];
    expect(presentReportTier(state, 'normal', 120)).toMatchObject({ task: { id: 3 }, status: 'running', percent: 100, viewable: false });
    expect(presentReportTier(state, 'deep', 120)).toMatchObject({ task: { id: 4 }, percent: 50, viewable: false });
  });

  it('uses the real hand frontier without adding position zero and clamps all progress', () => {
    expect(presentReportTier({ activeNormal: task({ status: 'running', analyzed_moves: 0 }) }, 'normal', 120).percent).toBe(0);
    expect(presentReportTier({ activeNormal: task({ status: 'running', analyzed_moves: 200 }) }, 'normal', 120))
      .toMatchObject({ analyzed: 120, total: 120, percent: 100 });
    expect(presentReportTier({ failedNormal: task({ status: 'failed', analyzed_moves: -1, total_moves: 0 }) }, 'normal', 0))
      .toMatchObject({ status: 'failed', percent: 0, viewable: false });
  });
});
