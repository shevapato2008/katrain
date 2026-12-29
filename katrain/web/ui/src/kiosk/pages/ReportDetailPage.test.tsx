import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode, type ReactNode } from 'react';
import { Link, MemoryRouter, Route, Routes } from 'react-router-dom';
import { ThemeProvider } from '@mui/material';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { BaipuLoadResponse } from '../../api/baipuApi';
import type { GeometryStatus } from '../../api/geometryApi';
import { REPORT_HINT_LED_COLORS } from '../../api/ledApi';
import type { ReportTaskMove, ReportTaskSummary } from '../../api/reportApi';
import type { UserGameDetail } from '../../api/userGamesApi';
import type { MoveAnalysis } from '../../types/live';
import { GeometryProvider } from '../context/GeometryContext';
import { VisionProvider } from '../context/VisionContext';
import { kioskTheme } from '../theme';

const navigate = vi.fn();
const refresh = vi.fn().mockResolvedValue(undefined);
const retry = vi.fn().mockResolvedValue(undefined);
const create = vi.fn();
const getReport = vi.fn();
const getMoves = vi.fn();
const getGame = vi.fn();
const setCurrentMove = vi.fn();
const playSound = vi.fn();
const hardwareMocks = vi.hoisted(() => ({
  hintShow: vi.fn().mockResolvedValue({ ok: true }),
  hintDismiss: vi.fn().mockResolvedValue({ ok: true }),
  visionStatus: vi.fn(),
  visionMonitor: vi.fn().mockResolvedValue(undefined),
  visionSetupMode: vi.fn().mockResolvedValue(undefined),
  visionMoveDetection: vi.fn().mockResolvedValue(undefined),
  visionExpectedBoard: vi.fn().mockResolvedValue(undefined),
  visionMonitorStep: vi.fn().mockResolvedValue(undefined),
  visionPause: vi.fn().mockResolvedValue(undefined),
  visionBind: vi.fn().mockResolvedValue(undefined),
  visionUnbind: vi.fn().mockResolvedValue(undefined),
  baipuLoad: vi.fn(),
  ledPoints: vi.fn().mockResolvedValue({ ok: true, connected: true, shown_at: null, errors: [] }),
  ledClear: vi.fn().mockResolvedValue({ ok: true, connected: true, shown_at: null, errors: [] }),
  geometryStatus: vi.fn(),
}));
let auth: { token: string | null; isAuthenticated: boolean; isLoading: boolean; isGuest: boolean; identityKey: string | null } = { token: 'token', isAuthenticated: true, isLoading: false, isGuest: false, identityKey: 'report-owner' };
let detail: ReturnType<typeof baseDetail>;
let boardProps: Record<string, unknown> = {};
const realHook = vi.hoisted(() => ({ enabled: false }));

vi.mock('react-router-dom', async (original) => ({
  ...(await original<typeof import('react-router-dom')>()),
  useNavigate: () => navigate,
}));
vi.mock('../../context/AuthContext', () => ({ useAuth: () => auth }));
vi.mock('../../features/report/useReportDetail', async (original) => {
  const actual = await original<typeof import('../../features/report/useReportDetail')>();
  return { useReportDetail: (...args: Parameters<typeof actual.useReportDetail>) => (
    realHook.enabled ? actual.useReportDetail(...args) : detail
  ) };
});
vi.mock('../../api/reportApi', async (original) => ({
  ...(await original<typeof import('../../api/reportApi')>()),
  ReportsAPI: {
    get: (...args: unknown[]) => getReport(...args),
    getMoves: (...args: unknown[]) => getMoves(...args),
    retry: (...args: unknown[]) => retry(...args),
    create: (...args: unknown[]) => create(...args),
  },
}));
vi.mock('../../api/userGamesApi', async (original) => ({
  ...(await original<typeof import('../../api/userGamesApi')>()),
  UserGamesAPI: { get: (...args: unknown[]) => getGame(...args) },
}));
vi.mock('../../hooks/useSound', () => ({ useSound: () => ({ play: playSound }) }));
vi.mock('../../utils/websocketUrl', () => ({ websocketUrl: (path: string) => path }));
vi.mock('../../api', async (original) => {
  const actual = await original<typeof import('../../api')>();
  return {
    ...actual,
    API: {
      ...actual.API,
      hintShow: (...args: unknown[]) => hardwareMocks.hintShow(...args),
      hintDismiss: (...args: unknown[]) => hardwareMocks.hintDismiss(...args),
      visionStatus: (...args: unknown[]) => hardwareMocks.visionStatus(...args),
      visionMonitor: (...args: unknown[]) => hardwareMocks.visionMonitor(...args),
      visionSetupMode: (...args: unknown[]) => hardwareMocks.visionSetupMode(...args),
      visionMoveDetection: (...args: unknown[]) => hardwareMocks.visionMoveDetection(...args),
      visionExpectedBoard: (...args: unknown[]) => hardwareMocks.visionExpectedBoard(...args),
      visionMonitorStep: (...args: unknown[]) => hardwareMocks.visionMonitorStep(...args),
      visionPause: (...args: unknown[]) => hardwareMocks.visionPause(...args),
      visionBind: (...args: unknown[]) => hardwareMocks.visionBind(...args),
      visionUnbind: (...args: unknown[]) => hardwareMocks.visionUnbind(...args),
    },
  };
});
vi.mock('../../api/baipuApi', async (original) => {
  const actual = await original<typeof import('../../api/baipuApi')>();
  return {
    ...actual,
    BaipuAPI: {
      ...actual.BaipuAPI,
      load: (...args: unknown[]) => hardwareMocks.baipuLoad(...args),
    },
  };
});
vi.mock('../../api/ledApi', async (original) => {
  const actual = await original<typeof import('../../api/ledApi')>();
  return {
    ...actual,
    LedAPI: {
      ...actual.LedAPI,
      points: (...args: unknown[]) => hardwareMocks.ledPoints(...args),
      clear: (...args: unknown[]) => hardwareMocks.ledClear(...args),
    },
  };
});
vi.mock('../../api/geometryApi', async (original) => {
  const actual = await original<typeof import('../../api/geometryApi')>();
  return {
    ...actual,
    GeometryAPI: {
      ...actual.GeometryAPI,
      status: (...args: unknown[]) => hardwareMocks.geometryStatus(...args),
    },
  };
});
// 盘是 canvas,jsdom 里画不出来 —— 换成一块能替它发出「点了哪一格」的桩。
// `Q10` 在 `ABCDEFGHJKLMNOPQRSTUVWXYZ`(跳 I)里 x=15、y=10−1=9;`A1` 是 (0,0)。
vi.mock('../../components/live/LiveBoard', () => ({
  default: (props: Record<string, unknown>) => {
    boardProps = props;
    const click = props.onIntersectionClick as ((x: number, y: number) => void) | undefined;
    return (
      <div data-testid="live-board" data-board-size={String(props.boardSize)} data-current-move={String(props.currentMove)}>
        <button onClick={() => (props.onTryMove as ((move: string) => void) | undefined)?.('D4')}>place try</button>
        <button onClick={() => click?.(15, 9)}>tap Q10</button>
        <button onClick={() => click?.(0, 0)}>tap A1</button>
      </div>
    );
  },
}));

const task: ReportTaskSummary = {
  id: 42,
  user_game_id: 'game id/汉字',
  status: 'running',
  report_type: 'deep',
  total_moves: 3,
  analyzed_moves: 2,
  requested_visits: 1000,
  started_at: null,
  completed_at: null,
};

const game: UserGameDetail = {
  id: 'game id/汉字', user_id: 1, title: '一场特别特别长的棋局标题',
  player_black: '黑方', player_white: '白方', black_rank: '9D', white_rank: '9D', result: null,
  board_size: 19, rules: 'chinese', komi: 7.5, move_count: 3, source: 'import', category: 'all',
  game_type: null, event: '测试赛事', round_name: '第一轮', game_date: null, created_at: null, updated_at: null,
  sgf_content: '(;GM[1]FF[4]SZ[19];B[pd];W[dd];B[qp])',
};

const analysis: MoveAnalysis = {
  id: 1, match_id: 'game id/汉字', move_number: 2, winrate: 0.62, score_lead: 3.2,
  visits: 1000, top_moves: [{ move: 'Q10', visits: 800, winrate: 0.64, score_lead: 4.1, prior: 0.5, pv: ['Q10', 'D10'], psv: 1 }],
  ownership: [[0.2]], move: 'D4', actual_player: 'B', delta_score: 0, delta_winrate: 0,
  is_brilliant: false, is_mistake: false, is_questionable: false,
};

/**
 * 逐手数据。**曲线和「重点手」都从它来** —— 传空数组的话曲线是空态、重点手是空态,
 * 那两块的断言就全成了空的。
 * 第 2 手黑掉 5 目(过失误线 −3),胜率 62% → 30%;第 1 行存着候选 Q10 ⇒「该走 Q10」。
 */
const reportMoves: ReportTaskMove[] = [
  {
    id: 0, task_id: 42, move_number: 0, status: 'success', winrate: 0.5, score_lead: 0,
    visits: 500, top_moves: null, ownership: null, actual_move: null, actual_player: null,
    delta_score: null, delta_winrate: null,
  },
  {
    id: 1, task_id: 42, move_number: 1, status: 'success', winrate: 0.62, score_lead: 3.2,
    visits: 500,
    top_moves: [{ move: 'Q10', visits: 800, winrate: 0.64, score_lead: 4.1, prior: 0.5, pv: ['Q10'], psv: 1 }],
    ownership: null, actual_move: 'D4', actual_player: 'W', delta_score: -0.2, delta_winrate: 0,
  },
  {
    id: 2, task_id: 42, move_number: 2, status: 'success', winrate: 0.30, score_lead: -1.8,
    visits: 500, top_moves: null, ownership: null, actual_move: 'C3', actual_player: 'B',
    delta_score: -5, delta_winrate: -0.32,
  },
];

/**
 * 带七档的逐手分析。**新的五个 tab 读的是 `analysisByMove`,不是 `moves`** ——
 * 旧的「重点手」按胜率掉点挑(那份实现 2026-09-14 已删),
 * 改版后走 `features/analysis/moveGrade`(按服务端判好的档位 + 目损挑),和 galaxy 同口径。
 * 夹具因此必须把档位喂进 `analysisByMove`,只喂 `moves` 的话四个 tab 全是空态,
 * 断言就成了「空的和空的一致」。
 *
 * `player` 一定要显式给:`selectPerSide` 按它分黑白,缺了会**静默**当成白方。
 */
const graded: Record<number, MoveAnalysis> = {
  1: {
    ...analysis, move_number: 1, player: 'W', move: 'D4', winrate: 0.62, score_lead: 3.2,
    grade: 'best', points_lost: 0, is_top_move: true, top_prior: 0.5, brilliance: null,
  },
  2: {
    ...analysis, player: 'B', move: 'C3', winrate: 0.30, score_lead: -1.8,
    grade: 'blunder', points_lost: 5, is_top_move: false, top_prior: 0.02, brilliance: null,
  },
  3: {
    ...analysis, move_number: 3, player: 'W', move: 'R11', winrate: 0.34, score_lead: -1.2,
    grade: 'brilliant', points_lost: 0, is_top_move: true, top_prior: 0.016, brilliance: 3,
  },
};

function baseDetail() {
  return {
    task, game, moves: reportMoves, analysisByMove: graded, currentMove: 2,
    setCurrentMove, loading: false, error: null as string | null, errorKind: null as string | null, refresh,
  };
}

function openDetails() {
  fireEvent.click(screen.getByRole('button', { name: '对局详情' }));
}
/** Inline chart tabs use buttons with aria-pressed, matching MoveGradePanel. */
function pickTab(name: string) {
  fireEvent.click(screen.getByRole('button', { name, exact: true }));
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail; });
  return { promise, resolve, reject };
}

function renderPage(taskId = '42') {
  return render(
    <ThemeProvider theme={kioskTheme}>
      <MemoryRouter initialEntries={[`/kiosk/report/${taskId}`]}>
        <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

import ReportDetailPage from './ReportDetailPage';


/**
 * 屏 20 复盘 · 报告 `/kiosk/report/:taskId`(L2 布局 A)。
 *
 * ⚠️ **这里一条几何都不断言。** 上一版有三处在 jsdom 里断言 `minWidth:48px` /
 * `aspectRatio:1` / `overflowY:auto` —— 那些数今天由 CSS 类给,jsdom 看不见类;
 * 而按钮的触摸靶、盘的方形、右栏 460 的纵向账,判据全在
 * `tests/kiosk-shell-geometry.spec.ts`(真浏览器量 1024×600)。
 *
 * 这份文件守的是「屏上说的是不是真的、点了之后发生了什么」。
 */
describe('屏 20 · 题头与状态', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    auth = { token: 'token', isAuthenticated: true, isLoading: false, isGuest: false, identityKey: 'report-owner' };
    detail = baseDetail();
    boardProps = {};
    realHook.enabled = false;
    retry.mockReset().mockResolvedValue(undefined);
    create.mockReset();
    getReport.mockReset();
    getMoves.mockReset();
    getGame.mockReset();
  });

  afterEach(() => vi.useRealTimers());

  // 顶栏在不在**不再是这一屏能决定的事**:2026-08-26 删掉了 `ImmersiveContext`,
  // `KioskLayout` 无条件渲染顶栏,判据搬到 `KioskLayout.test.tsx` 和真浏览器几何闸。
  // 这一条只留下它自己的部分 —— 盘按谱的路数画、题头念的是这一局是什么。
  it('盘按谱的路数画,题头念的是这一局是什么', () => {
    renderPage();
    expect(screen.getByTestId('live-board')).toHaveAttribute('data-board-size', '19');
    expect(screen.getByTestId('report-detail-status')).toHaveTextContent('生成中 · 深度报告');
    expect(within(screen.getByTestId('report-detail-ai')).getByTestId('report-detail-status')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: '对局详情' }));
    expect([...screen.getByTestId('report-detail-metadata').querySelectorAll('span')].map(span => span.textContent))
      .toEqual(['—', '中国规则', '贴目 7.5']);
    // 页控条的标题走的是复盘列表那套说法(同一局在两屏之间不许改口)
    expect(screen.getByTestId('report-detail-pagebar').textContent).toContain('导入的棋谱');
  });

  it('还在跑的时候写进度 —— 那会儿「一共多少手」说的是将来', () => {
    renderPage();
    expect(screen.getByTestId('report-detail-progress')).toHaveTextContent('已分析 2 / 3 手');
    // 排队/生成中不可能有耗时:completed_at 要到跑完才写。
    expect(screen.queryByText(/秒/)).toBeNull();
  });

  // 稿子这行写「每手算 2000 次 · 用了 6 分 12 秒」。耗时 2026-08-23 才接上
  // (`ReportTaskStatus` 补了 started_at / completed_at),**接不到时不许编**。
  it('跑完了照稿子写耗时', () => {
    detail = {
      ...baseDetail(),
      task: {
        ...task,
        status: 'completed',
        analyzed_moves: 3,
        started_at: '2026-08-23T01:00:00+08:00',
        completed_at: '2026-08-23T01:06:12+08:00',
      },
    };
    renderPage();
    openDetails();
    expect(screen.getByTestId('report-detail-progress')).toHaveTextContent('每手算 1000 次 · 用了 6分12秒');
  });

  // 这三条守的是同一件事:**耗时说不出来时,退回那句本来就真的话,不写「用了 0 秒」。**
  // 没有它,①云端还没补字段的盒子、②失败的任务、③两个章的时钟对不上的行,
  // 屏上都会出现一个编出来的耗时。
  it.each([
    ['云端还没补字段 —— 两个章都是 null', { status: 'completed', started_at: null, completed_at: null }],
    ['失败的任务 —— completed_at 被回队列的那条路清掉了', { status: 'failed', started_at: '2026-08-23T01:00:00+08:00', completed_at: null }],
    ['时钟对不上 —— 完成早于开始', { status: 'completed', started_at: '2026-08-23T01:06:12+08:00', completed_at: '2026-08-23T01:00:00+08:00' }],
  ] as const)('耗时拿不到就退回「一共多少手」:%s', (_name, patch) => {
    detail = {
      ...baseDetail(),
      task: { ...task, analyzed_moves: 3, ...patch } as ReportTaskSummary,
    };
    renderPage();
    openDetails();
    expect(screen.getByTestId('report-detail-progress')).toHaveTextContent('每手算 1000 次 · 3 手');
    expect(screen.getByTestId('report-detail-progress').textContent).not.toContain('用了');
  });

  it('状态和档位只认识那几个,别的照实说「未知」', () => {
    detail = {
      ...baseDetail(),
      task: { ...task, status: 'mystery', report_type: 'mystery' as unknown as ReportTaskSummary['report_type'] },
    };
    renderPage();
    expect(screen.getByTestId('report-detail-status')).toHaveTextContent('未知状态 · 类型未知');
    expect(screen.queryByText(/失败/)).toBeNull();
  });

  it.each([
    ['pending', '排队中'],
    ['completed', '已完成'],
  ] as const)('%s 也照样把盘画出来 —— 轮询归共享钩子管', (status, label) => {
    detail = { ...baseDetail(), task: { ...task, status } };
    renderPage();
    if (status === 'completed') openDetails();
    expect(screen.getByTestId('report-detail-status')).toHaveTextContent(label);
    expect(screen.getByTestId('live-board')).toBeVisible();
  });

  it.each([9, 13, 19])('%i 路盘照样接得住', (size) => {
    detail = { ...baseDetail(), game: { ...game, board_size: size, sgf_content: `(;SZ[${size}];B[aa])` } };
    renderPage();
    expect(screen.getByTestId('live-board')).toHaveAttribute('data-board-size', String(size));
  });

  // 盘那一圈坐标交给外壳画,盘自己那圈必须关掉 —— 两边都画就是两套坐标。
  // ⚠️ 关掉之后 `calculateBoardLayout` 的边距要跟着从 1.5 收回 0.5,
  // 那条对不对只有真浏览器量得出来(几何闸里那条「头尾两条线正对刻度带头尾两个字」)。
  it('盘自己那圈坐标是关掉的,四条刻度带由外壳画', () => {
    renderPage();
    expect(boardProps.showCoordinates).toBe(false);
    expect(document.querySelectorAll('.kiosk-board__ruler')).toHaveLength(4);
    expect(document.querySelectorAll('.kiosk-board__ruler--top span')).toHaveLength(19);
  });

});

describe('屏 20 · 推荐与着手评价的六个内联 tab', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    auth = { token: 'token', isAuthenticated: true, isLoading: false, isGuest: false, identityKey: 'report-owner' };
    detail = baseDetail();
    boardProps = {};
    realHook.enabled = false;
  });

  it('推荐默认选中，六页签内联切换图表和候选', () => {
    renderPage();
    expect(screen.queryByRole('dialog')).toBeNull();
    const tabs = within(screen.getByRole('group', { name: '着手评价' }));
    for (const name of ['推荐', '走势', '妙手', '失误', '发挥水准', 'AI吻合度']) {
      expect(tabs.getByRole('button', { name, exact: true })).toHaveAttribute('aria-pressed', String(name === '推荐'));
    }
    expect(screen.getByTestId('report-detail-ai')).toBeVisible();
    pickTab('走势');
    expect(screen.getByTestId('review-winrate-plot')).toBeVisible();
    expect(screen.queryByTestId('report-detail-ai')).toBeNull();
    pickTab('推荐');
    expect(screen.getByTestId('report-detail-ai')).toBeVisible();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByRole('button', { name: '分析', exact: true })).toBeNull();
  });

  it('放大和收起保留同一个图表、阶段、棋手筛选及选中手', () => {
    renderPage();
    pickTab('失误');
    fireEvent.click(screen.getByRole('button', { name: '布局', exact: true }));
    fireEvent.click(screen.getByRole('button', { name: '黑方', exact: true }));
    fireEvent.click(screen.getByTestId('grade-lollipop').querySelector('g')!);
    expect(setCurrentMove).toHaveBeenCalledWith(2);
    const panel = screen.getByTestId('grade-panel');
    const plot = screen.getByTestId('grade-lollipop');
    const line = screen.getByTestId('grade-selline');
    fireEvent.click(screen.getByRole('button', { name: '放大当前分析图表或推荐列表' }));
    const dialog = screen.getByRole('dialog', { name: '失误', exact: true });
    expect(within(dialog).getByTestId('grade-panel')).toBe(panel);
    expect(within(dialog).getByTestId('grade-lollipop')).toBe(plot);
    expect(screen.getAllByTestId('grade-panel')).toHaveLength(1);
    for (const name of ['失误', '布局', '黑方']) {
      expect(within(dialog).getByRole('button', { name, exact: true })).toHaveAttribute('aria-pressed', 'true');
    }
    fireEvent.click(within(dialog).getByRole('button', { name: '收起分析工作区' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByTestId('grade-panel')).toBe(panel);
    expect(screen.getByTestId('grade-lollipop')).toBe(plot);
    expect(screen.getByTestId('grade-selline')).toBe(line);
    expect(line).toHaveTextContent('第 2 手');
    for (const name of ['失误', '布局', '黑方']) {
      expect(screen.getByRole('button', { name, exact: true })).toHaveAttribute('aria-pressed', 'true');
    }
  });

  it('AI 推荐表保留着点、推荐度、目差、胜率四列', () => {
    renderPage();
    const table = screen.getByTestId('report-detail-ai');
    for (const col of ['着点', '推荐度', '目差', '胜率']) {
      expect(table.textContent).toContain(col);
    }
    expect(screen.getAllByTestId('ai-recommend-row').length).toBeGreaterThan(0);
  });

  it('旧报告无PSV时退回visits，分母仍包含全部候选', () => {
    const top_moves = Array.from({ length: 10 }, (_, i) => ({ ...analysis.top_moves[0], move: `A${i + 1}`, psv: 0, visits: i === 0 ? 900 : 100 }));
    detail = { ...baseDetail(), analysisByMove: { 2: { ...analysis, top_moves } } };
    renderPage();
    expect(screen.getAllByTestId('ai-recommend-row')[0]).toHaveTextContent('50%');
  });

  it('局面尚未算出时显示真实状态，不放候选占位或编造胜率', () => {
    detail = { ...baseDetail(), analysisByMove: {} };
    renderPage();
    expect(screen.queryAllByTestId('ai-recommend-row')).toHaveLength(0);
    expect(screen.queryAllByTestId('ai-recommend-empty-row')).toHaveLength(0);
    expect(within(screen.getByTestId('report-detail-ai')).getByText('当前局面暂无分析数据')).toBeVisible();
    expect(screen.getByTestId('report-detail-status')).toHaveTextContent('生成中 · 深度报告');
    expect(screen.getByTestId('report-detail-scores')).toHaveTextContent('—');
    expect(screen.getByTestId('report-detail-scores')).not.toHaveTextContent('0.0%');
    openDetails();
    expect(screen.getAllByTestId('report-detail-status')).toHaveLength(1);
    expect(screen.getAllByTestId('report-detail-progress')).toHaveLength(1);
    expect(within(screen.getByRole('dialog', { name: '对局详情' })).getByTestId('report-detail-status')).toHaveTextContent('生成中');
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    expect(screen.getByTestId('report-detail-status')).toHaveTextContent('生成中');
  });

  it('走势 tab:曲线按逐手数据画,并且多画一条目差', () => {
    renderPage();
    pickTab('走势');
    expect(screen.getByTestId('review-winrate-plot')).toHaveAttribute('data-state', 'plotted');
    expect(screen.getByTestId('review-lead-curve')).toBeInTheDocument();
    // 目差纵轴**必须对称** —— 不对称的话「0」这个字会指到不是 0 的高度上。
    const axis = screen.getByTestId('review-lead-axis').textContent ?? '';
    expect(axis).toMatch(/^\+(\d+)0\u2212\1$/);
  });

  // 稿子把滑块拿掉了,而 187 手的谱靠四个翻手键挪不到第 120 手 ——
  // 原来 `TrendChart` 的「点哪儿跳哪一手」落到曲线上,不能跟着控件一起丢。
  it('点曲线跳到那一手,并且画一条竖游标标出现在在哪', () => {
    renderPage();
    pickTab('走势');
    expect(screen.getByTestId('review-winrate-cursor')).toBeInTheDocument();
    const plot = screen.getByTestId('review-winrate-plot');
    plot.getBoundingClientRect = () => ({ left: 0, width: 100, top: 0, height: 96, right: 100, bottom: 96, x: 0, y: 0, toJSON: () => ({}) });
    fireEvent.click(plot, { clientX: 0 });
    expect(setCurrentMove).toHaveBeenCalledWith(0);
  });

  it('失误 tab:按七档挑,不再按胜率掉点', () => {
    renderPage();
    pickTab('失误');
    expect(screen.getByTestId('grade-lollipop')).toBeInTheDocument();
    // 默认那一态说的是计数与截断 —— 截断了必须说。
    fireEvent.click(screen.getByRole('button', { name: '失误 · 说明' }));
    expect(screen.getByText(/本阶段共/)).toBeInTheDocument();
  });

  // Fan 2026-09-02:「点击图表上每个点的时候下方会有具体解释文字」。
  it('失误 tab:点图上那一手,底下换成这一手的结论,并且跳到那一手', () => {
    renderPage();
    pickTab('失误');
    fireEvent.click(screen.getByTestId('grade-lollipop').querySelector('g') as Element);
    expect(setCurrentMove).toHaveBeenCalledWith(2);
    const line = screen.getByTestId('grade-selline');
    expect(line).toHaveAttribute('data-state', 'picked');
    expect(line.textContent).toContain('第 2 手');
    expect(line.textContent).toContain('恶手');
    expect(line.textContent).toContain('目损 5.0 目');
  });

  it('妙手 tab:结论里要说清**为什么妙**(先验多低),不只报一个级数', () => {
    renderPage();
    pickTab('妙手');
    fireEvent.click(screen.getByTestId('grade-lollipop').querySelector('g') as Element);
    const line = screen.getByTestId('grade-selline');
    expect(line.textContent).toContain('妙度 3');
    expect(line.textContent).toContain('1.6%');
  });

  it('发挥水准 tab:七档一档不少,黑白各画一根柱', () => {
    renderPage();
    pickTab('发挥水准');
    const cols = screen.getByTestId('grade-histogram').children;
    expect(cols).toHaveLength(7);
    expect(screen.getByTestId('grade-histogram').textContent).toContain('恶手');
  });

  // 这句是硬性的:一致率高低本来就取决于局面难度,而我们手上判作弊的证据一份都没有。
  it('AI吻合度 tab:两个视图都带那句免责,一个都不许省', () => {
    renderPage();
    pickTab('AI吻合度');
    expect(screen.getByTestId('grade-match-stats')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'AI吻合度 · 说明' }));
    expect(screen.getByText(/不能单独当作棋力或作弊的证据/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('dialog', { name: 'AI吻合度 · 说明' }).querySelector('button')!);
    pickTab('分布');
    expect(screen.getByTestId('grade-match-dist')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'AI吻合度 · 说明' }));
    expect(screen.getByText(/不能单独当作棋力或作弊的证据/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('dialog', { name: 'AI吻合度 · 说明' }).querySelector('button')!);
  });

  it('一手都评不出来时照实说,不摆一张空图', () => {
    detail = { ...baseDetail(), analysisByMove: {} };
    renderPage();
    pickTab('发挥水准');
    expect(screen.queryByTestId('grade-histogram')).toBeNull();
    expect(screen.getByText('本阶段没有已评级的着手')).toBeInTheDocument();
  });

  it('一手都没算出来时曲线不画线,写明为什么空', () => {
    detail = { ...baseDetail(), moves: [] };
    renderPage();
    pickTab('走势');
    const plot = screen.getByTestId('review-winrate-plot');
    expect(plot).toHaveAttribute('data-state', 'empty');
    expect(plot.querySelector('polyline')).toBeNull();
  });
});

describe('屏 20 · 盘上的交互', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    auth = { token: 'token', isAuthenticated: true, isLoading: false, isGuest: false, identityKey: 'report-owner' };
    detail = baseDetail();
    boardProps = {};
    realHook.enabled = false;
  });

  // 2026-08-26:这颗键叫**领地**不叫「形势」。它 `onClick` 翻 `showTerritory`,
  // 而 `ReportDetailPage:350` 把它喂给 `ownership={showTerritory ? ownership : null}`、
  // `:495` 按 `!ownership` 置灰 —— **开的就是 ownership 色块**。
  // 以前源码 fallback 写「形势」而 cn PO 写「领地」,`t()` 是翻译表赢 ⇒
  // **设备上一直是「领地」,而这条 jsdom 断言(翻译表不加载)一直在验一个屏上没有的词。**
  // 2026-09-02:这一排的名字、顺序、图标全部按 galaxy 的 `LiveMatchDisplayControls` 对齐
  // (Fan:「icon 还有名称也和 galaxy 界面中的不一致,这是不能接受的」)。
  // **顺序也是判据** —— 两端左起第一颗都得是「试下」,不然「一眼对应上」这句话不成立。
  it('动作保持试下、领地、支招、实体盘，显示保持手数、坐标，领地无数据时禁用', () => {
    detail = { ...baseDetail(), analysisByMove: { 2: { ...analysis, ownership: null } } };
    renderPage();
    const toggles = within(screen.getByTestId('report-detail-toggles')).getAllByRole('button');
    expect(toggles).toHaveLength(2);
    ['手数', '坐标'].forEach((name, index) => expect(toggles[index]).toHaveAccessibleName(name));
    const actions = within(screen.getByTestId('report-detail-actions')).getAllByRole('button');
    expect(actions).toHaveLength(4);
    ['试下', '领地', '支招', '实体盘'].forEach((name, index) => expect(actions[index]).toHaveAccessibleName(name));
    expect(screen.getByRole('button', { name: '领地' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '实体盘' })).toBeEnabled();
  });

  it('坐标仅切换外壳文字，刻度带和盘的参数保留', () => {
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: '坐标' }));
    expect(screen.getByTestId('report-detail-board')).toHaveAttribute('data-coordinates', 'false');
    expect(document.querySelectorAll('.kiosk-board__ruler')).toHaveLength(4);
    expect(document.querySelectorAll('.kiosk-board__ruler--top span')).toHaveLength(19);
    expect(boardProps.showCoordinates).toBe(false);
  });

  it('前七推荐追加第八行实战，按SGF白方转换候选，PSV分母含未展示的候选', () => {
    const top_moves = Array.from({ length: 10 }, (_, i) => ({ ...analysis.top_moves[0], move: `A${i + 1}`, psv: 1, visits: i === 0 ? 900 : 1 }));
    detail = { ...baseDetail(), game: { ...game, sgf_content: '(;SZ[19];B[pd];B[dd];W[qp])' }, analysisByMove: { 2: { ...analysis, top_moves } } };
    renderPage();
    const rows = screen.getAllByTestId('ai-recommend-row');
    expect(rows).toHaveLength(8);
    expect(rows[0]).toHaveTextContent('A1');
    expect(rows[6]).toHaveTextContent('A7');
    expect(rows[7]).toHaveTextContent('R4实战');
    expect(within(rows[7]).queryByTestId('hint-rank-badge-8')).toBeNull();
    expect(rows[0]).toHaveTextContent('10%');
    expect(rows[0]).toHaveTextContent('−4.1');
    expect(rows[0]).toHaveTextContent('36.0%');
    fireEvent.click(rows[0]);
    expect(boardProps.pvMoves).toEqual(['Q10', 'D10']);
    fireEvent.click(screen.getByRole('button', { name: '清除变化' }));
    expect(boardProps.pvMoves).toBeNull();
  });

  it('对局详情保留赛事、棋手段位、规则、贴目、状态及来源', () => {
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: '对局详情' }));
    const dialog = screen.getByRole('dialog');
    for (const text of ['测试赛事', '9D', '中国规则', '7.5', '生成中', 'import', '日期', '结果']) expect(dialog).toHaveTextContent(text);
  });

  it('三个显示开关真的传到盘上', () => {
    renderPage();
    expect(boardProps.showMoveNumbers).toBe(true);
    expect(boardProps.showTerritory).toBe(true);
    expect(boardProps.ownership).toEqual([[0.2]]);
    expect(boardProps.showAiMarkers).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    expect(boardProps.showAiMarkers).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '手数' }));
    expect(boardProps.showMoveNumbers).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '领地' }));
    expect(boardProps.showTerritory).toBe(false);
    expect(boardProps.ownership).toBeNull();
  });

  // 支招打开棋盘标记；点标记和点推荐列表都能预览候选变化。
  it('点盘上的 AI 标记打开它的后续,点别处收起', () => {
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    fireEvent.click(screen.getByText('tap Q10'));
    expect(boardProps.pvMoves).toEqual(['Q10', 'D10']);
    fireEvent.click(screen.getByText('tap A1'));
    expect(boardProps.pvMoves).toBeNull();
  });

  it('没打开「AI 推荐」时点盘不会凭空冒出一条变化', () => {
    renderPage();
    fireEvent.click(screen.getByText('tap Q10'));
    expect(boardProps.pvMoves).toBeNull();
  });

  it('翻手之后变化收起', () => {
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    fireEvent.click(screen.getByText('tap Q10'));
    fireEvent.click(screen.getByRole('button', { name: '上一手' }));
    expect(setCurrentMove).toHaveBeenCalledWith(1);
    expect(boardProps.pvMoves).toBeNull();
  });

  it('外部把游标挪走时变化收起', () => {
    const rendered = renderPage();
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    fireEvent.click(screen.getByText('tap Q10'));
    expect(boardProps.pvMoves).toEqual(['Q10', 'D10']);
    detail = { ...baseDetail(), currentMove: 1, analysisByMove: { 1: { ...analysis, move_number: 1 } } };
    rendered.rerender(
      <ThemeProvider theme={kioskTheme}><MemoryRouter initialEntries={['/kiosk/report/42']}>
        <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
      </MemoryRouter></ThemeProvider>,
    );
    expect(boardProps.pvMoves).toBeNull();
  });

  it('同一手的推荐被换掉时,选中的那条变化收起', () => {
    const rendered = renderPage();
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    fireEvent.click(screen.getByText('tap Q10'));
    detail = {
      ...baseDetail(),
      analysisByMove: { 2: { ...analysis, top_moves: [{ ...analysis.top_moves![0], move: 'R6', pv: ['R6'] }] } },
    };
    rendered.rerender(
      <ThemeProvider theme={kioskTheme}><MemoryRouter initialEntries={['/kiosk/report/42']}>
        <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
      </MemoryRouter></ThemeProvider>,
    );
    expect(boardProps.pvMoves).toBeNull();
    expect(screen.queryByTestId('report-detail-variation')).toBeNull();
    detail = baseDetail();
    rendered.rerender(
      <ThemeProvider theme={kioskTheme}><MemoryRouter initialEntries={['/kiosk/report/42']}>
        <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
      </MemoryRouter></ThemeProvider>,
    );
    expect(boardProps.pvMoves).toBeNull();
  });

  it('试下能落子，退出试下时清掉临时棋子', () => {
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    fireEvent.click(screen.getByText('place try'));
    expect(screen.getByTestId('report-detail-try').textContent).toContain('D4');
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    expect(screen.queryByTestId('report-detail-try')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    fireEvent.click(screen.getByText('place try'));
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    expect(boardProps.tryMoves).toBeUndefined();
  });

  it('基准手一变,试下的子就不再属于这一手了', () => {
    const rendered = renderPage();
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    fireEvent.click(screen.getByText('place try'));
    expect(screen.getByTestId('report-detail-try')).toBeVisible();
    detail = { ...baseDetail(), currentMove: 1 };
    rendered.rerender(
      <ThemeProvider theme={kioskTheme}><MemoryRouter initialEntries={['/kiosk/report/42']}>
        <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
      </MemoryRouter></ThemeProvider>,
    );
    expect(screen.queryByTestId('report-detail-try')).toBeNull();
    expect(boardProps.tryMoves).toEqual([]);
  });

  it('StrictMode 重放不会把已经丢掉的本地交互复活', () => {
    const view = (key: string) => (
      <StrictMode>
        <ThemeProvider theme={kioskTheme}><MemoryRouter key={key} initialEntries={['/kiosk/report/42']}>
          <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
        </MemoryRouter></ThemeProvider>
      </StrictMode>
    );
    const rendered = render(view('stable'));
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    fireEvent.click(screen.getByText('tap Q10'));
    detail = {
      ...baseDetail(),
      analysisByMove: { 2: { ...analysis, top_moves: [{ ...analysis.top_moves![0], move: 'R6', pv: ['R6'] }] } },
    };
    rendered.rerender(view('stable'));
    detail = baseDetail();
    rendered.rerender(view('stable'));
    expect(screen.queryByTestId('report-detail-variation')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    fireEvent.click(screen.getByText('place try'));
    detail = { ...baseDetail(), currentMove: 1 };
    rendered.rerender(view('stable'));
    detail = baseDetail();
    rendered.rerender(view('stable'));
    expect(screen.queryByTestId('report-detail-try')).toBeNull();
  });
});

describe('屏 20 · 翻手、出口与出错', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    auth = { token: 'token', isAuthenticated: true, isLoading: false, isGuest: false, identityKey: 'report-owner' };
    detail = baseDetail();
    boardProps = {};
    realHook.enabled = false;
    retry.mockReset().mockResolvedValue(undefined);
    create.mockReset();
  });

  afterEach(() => vi.useRealTimers());

  it('四个翻手键各跳各的,开局和末手各自灰掉一半', () => {
    detail = { ...baseDetail(), currentMove: 0 };
    renderPage();
    expect(screen.getByRole('button', { name: '回到开局' })).toBeDisabled();
    expect(screen.getByRole('button', { name: '上一手' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '跳到最后' }));
    expect(setCurrentMove).toHaveBeenCalledWith(3);
  });

  it('翻过手之后落一声子响,第一次加载那一帧不响', () => {
    detail = { ...baseDetail(), task: null, game: null, currentMove: 0, loading: true };
    const rendered = renderPage();
    detail = baseDetail();
    const again = () => rendered.rerender(
      <ThemeProvider theme={kioskTheme}><MemoryRouter initialEntries={['/kiosk/report/42']}>
        <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
      </MemoryRouter></ThemeProvider>,
    );
    again();
    expect(playSound).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '上一手' }));
    detail = { ...baseDetail(), currentMove: 1 };
    again();
    expect(playSound).toHaveBeenCalledWith('stone');
  });

  /**
   * `&from=report&task=42` 是 2026-08-24 屏 21 加的:研究屏有四个入口、回去的地方各不
   * 相同,而这一条和对局历史那一条的 URL 形状**一模一样**(都是 `?user_game_id=`)、
   * 反推不出来。`task` 让返回键回得到**这一份报告**,而不是报告列表。
   */
  it('「去研究」带着这一局的编号和出处过去,编号照原样编码', () => {
    renderPage();
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '去研究' }));
    expect(navigate).toHaveBeenCalledWith(
      '/kiosk/research?user_game_id=game+id%2F%E6%B1%89%E5%AD%97&from=report&task=42',
    );
  });

  it('失败报告重算先刷新，再重试同一个任务', async () => {
    detail = { ...baseDetail(), task: { ...task, status: 'failed' } };
    renderPage();
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '重算' }));
    await waitFor(() => expect(retry).toHaveBeenCalledWith('token', 42));
    expect(refresh).toHaveBeenCalled();
  });

  it.each(['normal', 'deep'] as const)('已完成的 %s 报告重算创建新任务并打开它', async (reportType) => {
    detail = { ...baseDetail(), task: { ...task, status: 'completed', report_type: reportType } };
    create.mockResolvedValueOnce({ ...task, id: 99, status: 'pending' });
    renderPage();
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '重算' }));
    await waitFor(() => expect(navigate).toHaveBeenCalledWith('/kiosk/report/99'));
    expect(create).toHaveBeenCalledWith('token', { user_game_id: task.user_game_id, report_type: reportType, force: true });
    expect(retry).not.toHaveBeenCalled();
  });

  it.each(['completed', 'failed'] as const)('refreshes and explains a busy conflict when recomputing a %s report', async status => {
    detail = { ...baseDetail(), task: { ...task, status } };
    const request = status === 'completed' ? create : retry;
    request.mockRejectedValueOnce(Object.assign(new Error('HTTP 409'), {
      status: 409, body: JSON.stringify({ detail: { code: 'report_game_busy' } }),
    }));
    renderPage();
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '重算' }));
    expect(await screen.findByText('这局已有报告在处理，请等它完成后再试')).toBeVisible();
    expect(refresh).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId('live-board')).toBeVisible();
    expect(navigate).not.toHaveBeenCalled();
  });

  it('新任务创建期间禁用重算，积分不足保留当前报告和错误', async () => {
    detail = { ...baseDetail(), task: { ...task, status: 'completed' } };
    const pending = deferred<ReportTaskSummary>();
    create.mockReturnValueOnce(pending.promise);
    renderPage();
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '重算' }));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    openDetails();
    expect(screen.getByRole('button', { name: /正在重试/ })).toBeDisabled();
    await act(async () => pending.reject(Object.assign(new Error('credits'), {
      status: 402, body: JSON.stringify({ detail: { code: 'insufficient_credits' } }),
    })));
    expect(await screen.findByText('重算没成 · 积分不足')).toBeVisible();
    expect(screen.getByTestId('live-board')).toBeVisible();
    expect(navigate).not.toHaveBeenCalled();
    expect(retry).not.toHaveBeenCalled();
  });

  it.each(['pending', 'running'] as const)('排队或运行中的 %s 任务不重复创建', (status) => {
    detail = { ...baseDetail(), task: { ...task, status } };
    renderPage();
    openDetails();
    expect(screen.getByRole('button', { name: '重算' })).toBeDisabled();
    expect(create).not.toHaveBeenCalled();
    expect(retry).not.toHaveBeenCalled();
  });

  it('切换报告后忽略旧报告创建完成的导航', async () => {
    detail = { ...baseDetail(), task: { ...task, status: 'completed' } };
    const pending = deferred<ReportTaskSummary>();
    create.mockReturnValueOnce(pending.promise);
    render(
      <ThemeProvider theme={kioskTheme}><MemoryRouter initialEntries={['/kiosk/report/42']}>
        <Link to="/kiosk/report/43">change report</Link>
        <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
      </MemoryRouter></ThemeProvider>,
    );
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '重算' }));
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
    detail = { ...baseDetail(), task: { ...task, id: 43 } };
    fireEvent.click(screen.getByRole('link', { name: 'change report' }));
    await act(async () => pending.resolve({ ...task, id: 99 }));
    expect(navigate).not.toHaveBeenCalled();
  });

  it('重算失败时话说出来(不印原文),盘和数据还在;重试加载能把那条错清掉', async () => {
    detail = { ...baseDetail(), task: { ...task, status: 'failed' } };
    retry.mockRejectedValueOnce(Object.assign(new Error('Request failed 503: {"detail":"x"}'), { status: 503 }));
    renderPage();
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '重算' }));
    expect(await screen.findByText('重算没成 · 云端暂时不可用')).toBeInTheDocument();
    expect(screen.queryByText(/Request failed/)).toBeNull();
    expect(screen.getByTestId('live-board')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: '重试加载' }));
    await waitFor(() => expect(screen.queryByText('重算没成 · 云端暂时不可用')).toBeNull());
  });

  it('没登录时只给一条路:回复盘列表', () => {
    auth = { token: null, isAuthenticated: false, isLoading: false, isGuest: true, identityKey: null };
    renderPage();
    expect(screen.getByText('请先登录后查看报告详情。')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: /复盘/ }));
    expect(navigate).toHaveBeenCalledWith('/kiosk/report');
  });

  it('谱缺了的时候说清楚,并给一条重新加载', () => {
    detail = { ...baseDetail(), game: { ...game, sgf_content: '' } };
    renderPage();
    expect(screen.getByText('没有可用于复盘展示的 SGF 数据。')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重新加载' }));
    expect(refresh).toHaveBeenCalled();
  });

  it('整份报告没有了:说「未找到复盘。」,不印原文,给重试', () => {
    detail = {
      ...baseDetail(), game: null,
      error: 'Request failed 404: {"detail":"Report task not found"}', errorKind: 'not_found',
    };
    renderPage();
    expect(screen.getByText('未找到复盘。')).toBeInTheDocument();
    expect(screen.queryByText(/Request failed/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '重试加载' }));
    expect(refresh).toHaveBeenCalled();
  });

  /**
   * N24 回归钉子(2026-09-14 调研):盒上报告接口全走云端,断网就是 503。
   * 以前这里写「未找到复盘。」,下面再印 `Request failed 503: {…}` —— 把「连不上」说成「找不到」。
   */
  it('云端暂时不可用时说「这份报告没读出来 · 云端暂时不可用」,不说「未找到」', () => {
    detail = {
      ...baseDetail(), game: null,
      error: 'Request failed 503: {"detail":"Remote report service unavailable"}', errorKind: 'offline',
    };
    renderPage();
    const block = screen.getByTestId('report-detail-error');
    expect(within(block).getByText('这份报告没读出来')).toBeInTheDocument();
    expect(within(block).getByText('云端暂时不可用')).toBeInTheDocument();
    expect(screen.queryByText('未找到复盘。')).toBeNull();
    expect(screen.queryByText(/Request failed/)).toBeNull();
  });

  it('一时的错不许把已经在屏上的东西清掉,也不印原文', () => {
    detail = { ...baseDetail(), error: 'Request failed 503: {"detail":"x"}', errorKind: 'offline' };
    renderPage();
    expect(screen.getByTestId('live-board')).toBeVisible();
    expect(screen.getByText('没刷新成功 · 云端暂时不可用')).toBeInTheDocument();
    expect(screen.queryByText(/Request failed/)).toBeNull();
  });

  it('换一份报告时,上一份的变化、试下和错都不许跟过来', async () => {
    detail = { ...baseDetail(), task: { ...task, status: 'failed' } };
    retry.mockRejectedValueOnce(new Error('旧任务重试失败'));
    render(
      <ThemeProvider theme={kioskTheme}>
        <MemoryRouter initialEntries={['/kiosk/report/42']}>
          <Link to="/kiosk/report/43">change report</Link>
          <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    fireEvent.click(screen.getByText('place try'));
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '重算' }));
    expect(await screen.findByText('重算没成')).toBeVisible();

    detail = {
      ...baseDetail(),
      task: { ...task, id: 43, user_game_id: 'game-43' },
      game: { ...game, id: 'game-43', title: '新报告' },
    };
    fireEvent.click(screen.getByRole('link', { name: 'change report' }));
    expect(screen.queryByTestId('report-detail-variation')).toBeNull();
    expect(screen.queryByTestId('report-detail-try')).toBeNull();
    expect(screen.queryByText('重算没成')).toBeNull();
  });
});

describe('屏 20 · 接真钩子的轮询', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    auth = { token: 'token', isAuthenticated: true, isLoading: false, isGuest: false, identityKey: 'report-owner' };
    detail = baseDetail();
    realHook.enabled = true;
    retry.mockReset().mockResolvedValue(undefined);
    create.mockReset();
    getReport.mockReset();
    getMoves.mockReset().mockResolvedValue([]);
    getGame.mockReset().mockResolvedValue(game);
  });

  afterEach(() => vi.useRealTimers());

  it('先等过期那张快照,再重跑,拿到新快照后接着轮询', async () => {
    vi.useFakeTimers();
    const oldSnapshot = deferred<ReportTaskSummary>();
    getReport
      .mockResolvedValueOnce({ ...task, status: 'failed' })
      .mockImplementationOnce(() => oldSnapshot.promise)
      .mockResolvedValueOnce({ ...task, status: 'running' })
      .mockResolvedValueOnce({ ...task, status: 'completed', analyzed_moves: 3 });

    renderPage();
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    openDetails();
    fireEvent.click(screen.getByRole('button', { name: '重算' }));
    expect(getReport).toHaveBeenCalledTimes(2);
    expect(retry).not.toHaveBeenCalled();

    await act(async () => {
      oldSnapshot.resolve({ ...task, status: 'failed' });
      await Promise.resolve(); await Promise.resolve(); await Promise.resolve();
    });
    expect(retry).toHaveBeenCalledWith('token', 42);
    expect(getReport).toHaveBeenCalledTimes(3);
    expect(screen.getByTestId('report-detail-status')).toHaveTextContent('生成中');

    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(getReport).toHaveBeenCalledTimes(4);
    openDetails();
    expect(screen.getByTestId('report-detail-status')).toHaveTextContent('已完成');
  });

  it('两秒一轮,拿到终态就停', async () => {
    vi.useFakeTimers();
    getReport
      .mockResolvedValueOnce({ ...task, status: 'running' })
      .mockResolvedValueOnce({ ...task, status: 'completed', analyzed_moves: 3 });

    renderPage();
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(getReport).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1999); });
    expect(getReport).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(getReport).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(6000); });
    expect(getReport).toHaveBeenCalledTimes(2);
  });
});

/**
 * 让子局的两套下标。**盘上的 `moves` 里前几个是摆上去的让子石,而报告的 `move_number`
 * 只数真正的着手**(后端 `katrain/cron/sgf.py` 把摆子单独走 `initialStones`)。
 * 不把这个偏移加回去,让子局滑到第 k 手时盘面是对的、右边的分析却是第 k+让子数 手的 ——
 * 而**屏上没有任何东西会说它错位了**:胜率有、曲线有、推荐也有,只是都不属于这一手。
 */
describe('屏 20 · 让子局的下标要对得上', () => {
  const handicapGame = {
    ...game,
    move_count: 2,
    sgf_content: '(;GM[1]FF[4]SZ[19]HA[2]AB[dd][pp];W[qq];B[cc])',
  };

  beforeEach(() => {
    vi.clearAllMocks();
    auth = { token: 'token', isAuthenticated: true, isLoading: false, isGuest: false, identityKey: 'report-owner' };
    boardProps = {};
    realHook.enabled = false;
  });

  it('第 0 手:盘上是两颗让子石,不是空盘', () => {
    detail = { ...baseDetail(), game: handicapGame, currentMove: 0, analysisByMove: {} };
    renderPage();
    expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '2');
    expect(boardProps.moves).toEqual(['D16', 'Q4', 'R3', 'C17']);
  });

  it('第 1 手:盘上是让子石加白第一手', () => {
    detail = { ...baseDetail(), game: handicapGame, currentMove: 1, analysisByMove: {} };
    renderPage();
    expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '3');
  });

  it('走到最后一手就走不动了 —— 上限数的是着手,不数让子石', () => {
    // 上限要是把两颗让子石也算进去,「下一手 / 跳到最后」在真正的末手之后还是亮的,
    // 点下去停在两个根本不存在的手数上,那两格永远不会有分析。
    detail = {
      ...baseDetail(),
      game: handicapGame,
      currentMove: 2,
      analysisByMove: {},
      task: { ...task, status: 'completed', total_moves: 2, analyzed_moves: 2 },
    };
    renderPage();
    const nav = screen.getByTestId('report-detail-movenav');
    for (const label of ['下一手', '跳到最后']) {
      expect(within(nav).getByLabelText(label)).toBeDisabled();
    }
  });

  it('还没到末手时该亮着 —— 一律禁掉也叫「过」', () => {
    detail = {
      ...baseDetail(), game: handicapGame, currentMove: 1, analysisByMove: {},
      task: { ...task, status: 'completed', total_moves: 2, analyzed_moves: 2 },
    };
    renderPage();
    const nav = screen.getByTestId('report-detail-movenav');
    expect(within(nav).getByLabelText('下一手')).toBeEnabled();
  });

  it('分先局没有偏移 —— 加错方向比不加还坏', () => {
    detail = { ...baseDetail(), currentMove: 2 };
    renderPage();
    expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '2');
  });
});


describe('屏 20 · 报告内联实体盘', () => {
  class FakeSocket {
    static instances: FakeSocket[] = [];
    onopen: (() => void) | null = null;
    onclose: (() => void) | null = null;
    onmessage: ((event: { data: string }) => void) | null = null;
    onerror: ((err: unknown) => void) | null = null;
    close = vi.fn();
    constructor() { FakeSocket.instances.push(this); }
  }

  const renderWithHardware = (taskId = '42', wrapper?: (children: ReactNode) => ReactNode) => {
    const core = (
      <VisionProvider>
        <GeometryProvider>
          <Routes><Route path="/kiosk/report/:taskId" element={<ReportDetailPage />} /></Routes>
        </GeometryProvider>
      </VisionProvider>
    );
    return render(
      <ThemeProvider theme={kioskTheme}>
        <MemoryRouter initialEntries={[`/kiosk/report/${taskId}`]}>
          {wrapper ? wrapper(core) : core}
        </MemoryRouter>
      </ThemeProvider>,
    );
  };

  beforeEach(() => {
    vi.clearAllMocks();
    FakeSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeSocket);
    auth = { token: 'token', isAuthenticated: true, isLoading: false, isGuest: false, identityKey: 'report-owner' };
    detail = baseDetail();
    boardProps = {};
    realHook.enabled = false;
    hardwareMocks.hintShow.mockClear();
    hardwareMocks.hintDismiss.mockClear();
    hardwareMocks.ledPoints.mockClear().mockResolvedValue({ ok: true, connected: true, shown_at: null, errors: [] });
    hardwareMocks.ledClear.mockClear().mockResolvedValue({ ok: true, connected: true, shown_at: null, errors: [] });
    hardwareMocks.visionMonitor.mockClear().mockResolvedValue(undefined);
    hardwareMocks.visionSetupMode.mockClear().mockResolvedValue(undefined);
    hardwareMocks.visionMoveDetection.mockClear().mockResolvedValue(undefined);
    hardwareMocks.visionExpectedBoard.mockClear().mockResolvedValue(undefined);
    hardwareMocks.visionMonitorStep.mockClear().mockResolvedValue(undefined);
    hardwareMocks.visionPause.mockClear().mockResolvedValue(undefined);
    hardwareMocks.visionStatus.mockResolvedValue({
      enabled: true,
      camera_connected: true,
      pose_locked: true,
      sync_state: 'idle',
      bound_session_id: null,
      recognition_ready: true,
      led_connected: true,
    });
    hardwareMocks.geometryStatus.mockResolvedValue({
      phase: 'ready',
      session_calibrated: true,
      last_valid: true,
      capabilities: { camera_ready: true, led_ready: true, geometry_ready: true },
    } satisfies GeometryStatus);
    hardwareMocks.baipuLoad.mockResolvedValue({
      board_size: 19,
      total_steps: 3,
      steps: [
        { kind: 'move', move_index: 0, property: 'B', row: 3, col: 15, color: 'B', removed: [], board_hash: 'h1' },
        { kind: 'move', move_index: 1, property: 'W', row: 3, col: 3, color: 'W', removed: [], board_hash: 'h2' },
        { kind: 'move', move_index: 2, property: 'B', row: 15, col: 15, color: 'B', removed: [], board_hash: 'h3' },
      ],
    } satisfies BaipuLoadResponse);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('实体盘关闭时切换支招仅在电子盘生效，绝不触发硬件提示或LED', () => {
    detail = { ...baseDetail(), task: { ...task, status: 'completed' } };
    renderPage();
    expect(boardProps.showAiMarkers).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    expect(boardProps.showAiMarkers).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    expect(boardProps.showAiMarkers).toBe(false);
    expect(hardwareMocks.hintShow).not.toHaveBeenCalled();
    expect(hardwareMocks.hintDismiss).not.toHaveBeenCalled();
    expect(hardwareMocks.ledPoints).not.toHaveBeenCalled();
    expect(hardwareMocks.ledClear).not.toHaveBeenCalled();
    expect(FakeSocket.instances).toHaveLength(0);
  });

  it('点击实体盘留在报告页、重置到第0手并禁用自动播放', async () => {
    detail = { ...baseDetail(), currentMove: 2 };
    renderPage();
    const physicalBtn = screen.getByRole('button', { name: '实体盘' });
    expect(physicalBtn).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByLabelText('播放')).toBeEnabled();

    fireEvent.click(physicalBtn);
    await waitFor(() => expect(hardwareMocks.baipuLoad).toHaveBeenCalledWith({ sgf: game.sgf_content }));
    expect(navigate).not.toHaveBeenCalledWith(expect.stringContaining('/kiosk/baipu/session/'), expect.anything());
    expect(physicalBtn).toHaveAttribute('aria-pressed', 'true');
    expect(setCurrentMove).toHaveBeenCalledWith(0);
    expect(screen.getByLabelText('播放')).toBeDisabled();
  });

  it('非19路个人报告禁止开启实体盘', () => {
    detail = { ...baseDetail(), game: { ...game, board_size: 9, sgf_content: '(;SZ[9];B[dd])' } };
    renderPage();
    expect(screen.getByRole('button', { name: '实体盘' })).toBeDisabled();
  });

  it('串联真实物理摆谱、推进游标、支招稳态彩虹灯与关闭清灯', async () => {
    realHook.enabled = true;
    const move1Analysis: ReportTaskMove = {
      id: 1, task_id: 42, move_number: 1, status: 'success', winrate: 0.55, score_lead: 1.2,
      visits: 500,
      top_moves: [
        { move: 'Q10', visits: 800, winrate: 0.64, score_lead: 4.1, prior: 0.5, pv: ['Q10'], psv: 1 },
        { move: 'D4', visits: 400, winrate: 0.52, score_lead: 0.8, prior: 0.3, pv: ['D4'], psv: 1 },
      ],
      ownership: null, actual_move: 'D16', actual_player: 'W', delta_score: 0, delta_winrate: 0,
    };
    const move2Analysis: ReportTaskMove = {
      id: 2, task_id: 42, move_number: 2, status: 'success', winrate: 0.48, score_lead: -0.5,
      visits: 500,
      top_moves: [
        { move: 'Q4', visits: 700, winrate: 0.52, score_lead: 0.5, prior: 0.4, pv: ['Q4'], psv: 1 },
        { move: 'R14', visits: 300, winrate: 0.49, score_lead: -0.1, prior: 0.2, pv: ['R14'], psv: 1 },
      ],
      ownership: null, actual_move: 'Q4', actual_player: 'B', delta_score: 0, delta_winrate: 0,
    };
    getReport.mockResolvedValue({ ...task, status: 'completed', total_moves: 3, analyzed_moves: 3 });
    getMoves.mockResolvedValue([reportMoves[0], move1Analysis, move2Analysis]);
    getGame.mockResolvedValue(game);

    renderWithHardware('42');
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '2'));
    await waitFor(() => expect(hardwareMocks.geometryStatus).toHaveBeenCalled());
    await waitFor(() => expect(hardwareMocks.visionStatus).toHaveBeenCalled());

    fireEvent.click(screen.getByRole('button', { name: '实体盘' }));
    expect(navigate).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '0'));
    expect(screen.getByRole('button', { name: '实体盘' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByLabelText('播放')).toBeDisabled();

    await waitFor(() => expect(hardwareMocks.baipuLoad).toHaveBeenCalledWith({ sgf: game.sgf_content }));
    await waitFor(() => expect(FakeSocket.instances).toHaveLength(1));
    act(() => { FakeSocket.instances[0].onopen?.(); });
    await waitFor(() => expect(hardwareMocks.visionSetupMode).toHaveBeenCalledTimes(1));

    const setupId0 = hardwareMocks.visionSetupMode.mock.calls[0][1] as string;
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: { setup_id: setupId0 } }) });
    });
    await waitFor(() => expect(hardwareMocks.ledPoints).toHaveBeenLastCalledWith([
      { row: 3, col: 15, color: 'black' },
    ]));

    // Confirm move 1 -> cursor advances 0 -> 1
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 3, col: 15, color: 1 } }) });
    });
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '1'));
    await waitFor(() => expect(hardwareMocks.ledPoints).toHaveBeenLastCalledWith([
      { row: 3, col: 3, color: 'white' },
    ]));

    // Confirm move 2 -> cursor advances 1 -> 2
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 3, col: 3, color: 2 } }) });
    });
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '2'));
    await waitFor(() => expect(hardwareMocks.ledPoints).toHaveBeenLastCalledWith([
      { row: 15, col: 15, color: 'black' },
    ]));

    // Open 支招 -> pauses recognition and lights steady rainbow LEDs without showing notice
    hardwareMocks.visionMoveDetection.mockClear();
    hardwareMocks.visionPause.mockClear();
    hardwareMocks.ledPoints.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    await waitFor(() => expect(hardwareMocks.visionMoveDetection).toHaveBeenCalledWith(false));
    await waitFor(() => expect(hardwareMocks.visionPause).toHaveBeenCalledWith(true));
    await waitFor(() => expect(hardwareMocks.ledPoints).toHaveBeenCalledWith([
      { row: 15, col: 15, color: REPORT_HINT_LED_COLORS[0] },
      { row: 5, col: 16, color: REPORT_HINT_LED_COLORS[1] },
    ]));
    expect(screen.queryByTestId('report-physical-notice')).toBeNull();

    // Close 支招 -> resumes recognition and re-lights step guide LED
    hardwareMocks.visionSetupMode.mockClear();
    hardwareMocks.visionPause.mockClear();
    hardwareMocks.ledPoints.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    await waitFor(() => expect(hardwareMocks.visionSetupMode).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(hardwareMocks.visionPause).toHaveBeenCalledWith(false));
    const restoreSetupId = hardwareMocks.visionSetupMode.mock.calls[0][1] as string;
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: { setup_id: restoreSetupId } }) });
    });
    await waitFor(() => expect(hardwareMocks.ledPoints).toHaveBeenLastCalledWith([
      { row: 15, col: 15, color: 'black' },
    ]));

    // Turn off 实体盘 -> clears LEDs and stays on report page
    hardwareMocks.ledClear.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '实体盘' }));
    expect(screen.getByRole('button', { name: '实体盘' })).toHaveAttribute('aria-pressed', 'false');
    await waitFor(() => expect(hardwareMocks.ledClear).toHaveBeenCalled());
    expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '2');
    expect(navigate).not.toHaveBeenCalled();
  });

  it('plays stone sound synchronously on physical MOVE_CONFIRMED without double-playing, and manual clicks keep playing', async () => {
    // Part 1: verify synchronous firing alongside onMoveChange (before React state/effect updates).
    detail = { ...baseDetail(), currentMove: 0 };
    renderWithHardware('42');
    await waitFor(() => expect(hardwareMocks.geometryStatus).toHaveBeenCalled());
    await waitFor(() => expect(hardwareMocks.visionStatus).toHaveBeenCalled());

    playSound.mockClear();
    setCurrentMove.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '实体盘' }));
    await waitFor(() => expect(FakeSocket.instances).toHaveLength(1));
    act(() => { FakeSocket.instances[0].onopen?.(); });
    await waitFor(() => expect(hardwareMocks.visionSetupMode).toHaveBeenCalledTimes(1));
    const setupIdMock = hardwareMocks.visionSetupMode.mock.calls[0][1] as string;
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: { setup_id: setupIdMock } }) });
    });
    await waitFor(() => expect(hardwareMocks.ledPoints).toHaveBeenCalled());

    setCurrentMove.mockClear();
    playSound.mockClear();
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 3, col: 15, color: 1 } }) });
    });
    await waitFor(() => expect(setCurrentMove).toHaveBeenCalledWith(1));
    expect(playSound).toHaveBeenCalledExactlyOnceWith('stone');
    expect(playSound.mock.invocationCallOrder[0]).toBeLessThan(setCurrentMove.mock.invocationCallOrder[0]);
  });

  it('does not double-play on real cursor advance and keeps manual clicks playing after physical match', async () => {
    realHook.enabled = true;
    getReport.mockResolvedValue({ ...task, status: 'completed', total_moves: 3, analyzed_moves: 3 });
    getMoves.mockResolvedValue(reportMoves);
    getGame.mockResolvedValue(game);

    renderWithHardware('42');
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '2'));
    await waitFor(() => expect(hardwareMocks.geometryStatus).toHaveBeenCalled());
    await waitFor(() => expect(hardwareMocks.visionStatus).toHaveBeenCalled());

    playSound.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '实体盘' }));
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '0'));
    await waitFor(() => expect(FakeSocket.instances).toHaveLength(1));
    act(() => { FakeSocket.instances[0].onopen?.(); });
    await waitFor(() => expect(hardwareMocks.visionSetupMode).toHaveBeenCalledTimes(1));

    const setupId0 = hardwareMocks.visionSetupMode.mock.calls[0][1] as string;
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: { setup_id: setupId0 } }) });
    });
    expect(playSound).not.toHaveBeenCalled();

    // Confirm move 1: sound plays once only (no post-render duplicate).
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 3, col: 15, color: 1 } }) });
    });
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '1'));
    expect(playSound).toHaveBeenCalledTimes(1);

    // Confirm move 2: sound plays once again (total 2).
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 3, col: 3, color: 2 } }) });
    });
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '2'));
    expect(playSound).toHaveBeenCalledTimes(2);

    // Manual backward click still plays via useReplayStoneSound.
    fireEvent.click(screen.getByRole('button', { name: '上一手' }));
    await waitFor(() => expect(screen.getByTestId('live-board')).toHaveAttribute('data-current-move', '1'));
    expect(playSound).toHaveBeenCalledTimes(3);
  });
});
