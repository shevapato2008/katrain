import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { useLayoutEffect, useRef, type ReactNode } from 'react';
import { ThemeProvider } from '@mui/material';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { ReportTaskMove, ReportTaskSummary } from '../../api/reportApi';
import type { UserGameDetail, UserGameSummary } from '../../api/userGamesApi';
import { LedAPI } from '../../api/ledApi';
import { API, ApiError } from '../../api';
import type { AuthStatus } from '../../context/AuthContext';
import type { BillingQuote } from '../../features/membership/types';
import { kioskTheme } from '../theme';
import ReportsPage from './ReportsPage';

/**
 * 屏 19 复盘 `/kiosk/report`。
 *
 * ⚠️ **这里一条几何都不断言。** jsdom 没有布局引擎 —— 「只有中间那块滚」「露一半」
 * 「右栏恒 680」判在 `tests/kiosk-shell-geometry.spec.ts`(真浏览器量 1024×600)。
 * 上一版有一个 `ReportsPage.layout.test.tsx` 在 jsdom 里断言 `flex:1` / `minHeight:0`,
 * 它断的是**声明**不是**结论**(把它原样搬进真浏览器不可能失败),而且它的断言对象
 * (`report-preview-region` / `PlaybackBar`)本轮整块没了 —— **已删**。
 *
 * 这份文件守的是「屏上说的是不是真的」:提子有没有减掉、没算过的时候写不写「未分析」、
 * 四种分析状态是不是各有各的样子、迟到的接口回包会不会盖掉新结果。
 */

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  get: vi.fn(),
  create: vi.fn(),
  deleteGame: vi.fn(),
  getAlbum: vi.fn(),
  getAlbums: vi.fn(),
  navigate: vi.fn(),
  baipuLoad: vi.fn(),
  getMoves: vi.fn(),
  createReport: vi.fn(),
  retryReport: vi.fn(),
  refreshTasks: vi.fn(),
  clearError: vi.fn(),
  language: 'cn',
  translations: {} as Record<string, string>,
  hookResult: {} as Record<string, unknown>,
  auth: { token: 'token', isAuthenticated: true, identityKey: 'user:a', status: 'authenticated', user: { username: '阿福' } } as {
    token: string | null; isAuthenticated: boolean; identityKey?: string; status?: AuthStatus; user: { username: string };
  },
}));

// 可以逐条改:严格盒端 SSO 里 token 恒为 null 而人是登录的 —— 这两个量在盒上本来就不同步,
// 夹具只给「token 非空」就永远测不到盒子上的那条路。
vi.mock('../../context/AuthContext', () => ({ useAuth: () => mocks.auth }));
vi.mock('../../hooks/useTranslation', () => ({ useTranslation: () => ({
  lang: mocks.language,
  t: (key: string, fallback?: string) => mocks.translations[key] ?? fallback ?? key,
}) }));
vi.mock('../../api/userGamesApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/userGamesApi')>();
  return { ...actual, UserGamesAPI: { ...actual.UserGamesAPI, list: mocks.list, get: mocks.get, create: mocks.create, delete: mocks.deleteGame } };
});
vi.mock('../../api/kifuApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/kifuApi')>();
  return { ...actual, KifuAPI: { ...actual.KifuAPI, getAlbum: mocks.getAlbum, getAlbums: mocks.getAlbums } };
});
vi.mock('../../api/baipuApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/baipuApi')>();
  return { ...actual, BaipuAPI: { ...actual.BaipuAPI, load: mocks.baipuLoad } };
});
vi.mock('../../api/reportApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/reportApi')>();
  return { ...actual, ReportsAPI: { ...actual.ReportsAPI, getMoves: mocks.getMoves } };
});
vi.mock('../../features/report/useReportTasks', () => ({
  useReportTasks: () => mocks.hookResult,
}));
vi.mock('react-router-dom', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router-dom')>();
  return { ...actual, useNavigate: () => mocks.navigate };
});

const game = (id: string, over: Partial<UserGameSummary> = {}): UserGameSummary => ({
  id, user_id: 1, title: null, player_black: '阿福', player_white: 'KataGo',
  black_rank: null, white_rank: '6 级', result: 'W+R', board_size: 19, rules: 'chinese',
  komi: 7.5, move_count: 187, source: 'play_ai', category: 'game', game_type: 'free',
  event: null, round_name: null, game_date: '2026-08-20',
  created_at: '2026-08-20T15:12:00', updated_at: null,
  ...over,
});
const detail = (summary: UserGameSummary, sgf?: string): UserGameDetail => ({
  ...summary,
  sgf_content: sgf ?? `(;FF[4]GM[1]SZ[${summary.board_size}];B[pd];W[dd])`,
});
const response = (items: UserGameSummary[], page = 1, total = items.length) => ({ items, total, page, page_size: 20 });

const step = (over: Record<string, unknown>) => ({
  kind: 'move', move_index: 0, property: 'B', row: null, col: null, color: null,
  removed: [], board_hash: '', ...over,
});
// 第 3 步白子落 Q4 并把第 1 步那颗 Q16 提掉 —— 终局盘上不许还留着 Q16。
const STEPS = [
  step({ move_index: 0, property: 'B', row: 3, col: 15, color: 'B' }),   // Q16
  step({ move_index: 1, property: 'W', row: 3, col: 3, color: 'W' }),    // D16
  step({ move_index: 2, property: 'W', row: 15, col: 15, color: 'W', removed: [{ row: 3, col: 15 }] }), // Q4 提 Q16
];

const task = (over: Partial<ReportTaskSummary> = {}): ReportTaskSummary => ({
  id: 41, user_game_id: 'a', status: 'completed', report_type: 'normal',
  total_moves: 187, analyzed_moves: 187, requested_visits: 500, ...over,
});

const reportMove = (over: Partial<ReportTaskMove>): ReportTaskMove => ({
  id: over.move_number ?? 0, task_id: 41, move_number: 0, status: 'success',
  winrate: null, score_lead: null, visits: 500, top_moves: null, ownership: null,
  actual_move: null, actual_player: null, delta_score: null, delta_winrate: null,
  ...over,
});
// 黑一手掉 4 分(过失误线)、一手赚 3 分(过妙手线)。
const MOVES: ReportTaskMove[] = [
  reportMove({ move_number: 0, winrate: 0.5, score_lead: 0 }),
  reportMove({ move_number: 1, winrate: 0.3, score_lead: -4, actual_player: 'B', delta_score: -4 }),
  reportMove({ move_number: 2, winrate: 0.35, score_lead: -5, actual_player: 'W', delta_score: -1 }),
  reportMove({ move_number: 3, winrate: 0.55, score_lead: -2, actual_player: 'B', delta_score: 3 }),
];

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location">{location.pathname}{location.search}</div>;
}

function renderPage(route = '/kiosk/report') {
  const element = () => (
    <ThemeProvider theme={kioskTheme}>
      <MemoryRouter initialEntries={[route]}>
        <Routes>
          <Route path="/kiosk/report" element={<><ReportsPage /><LocationProbe /></>} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>
  );
  const view = render(element());
  return { ...view, refresh: () => view.rerender(element()) };
}

/**
 * 只读**第一帧**:外层的 layout effect 在子树第一次提交之后、任何 `useEffect` 之前跑,
 * 读到的正是「列表请求还没发出去」那一刻屏上写着什么。`render` 返回时 effect 早跑完了,
 * 直接查 DOM 看不见这一帧。
 */
function renderFirstFrame(route = '/kiosk/report') {
  const frames: string[] = [];
  function FirstFrame({ children }: { children: ReactNode }) {
    const ref = useRef<HTMLDivElement>(null);
    useLayoutEffect(() => { frames.push(ref.current?.textContent ?? ''); }, []);
    return <div ref={ref}>{children}</div>;
  }
  render(
    <ThemeProvider theme={kioskTheme}>
      <MemoryRouter initialEntries={[route]}>
        <FirstFrame><ReportsPage /></FirstFrame>
      </MemoryRouter>
    </ThemeProvider>,
  );
  return frames;
}

const rows = () => screen.getAllByTestId('review-row');
const cellValue = (label: string) =>
  screen.getByText(label).closest('.kiosk-status__cell')!.querySelector('.kiosk-status__v')!.textContent;
const stones = () => document.querySelectorAll('.kiosk-mini-board [data-stone]');
const stoneAt = (coord: string) => document.querySelector(`.kiosk-mini-board [data-at="${coord}"]`);

beforeEach(() => {
  vi.clearAllMocks();
  mocks.language = 'cn';
  mocks.translations = { 'result:black_win': '黑胜', 'result:white_win': '白胜' };
  mocks.auth = { token: 'token', isAuthenticated: true, identityKey: 'user:a', status: 'authenticated', user: { username: '阿福' } };
  mocks.list.mockResolvedValue(response([game('a'), game('b', { player_white: '柯洁', white_rank: '九段' })]));
  mocks.get.mockImplementation(async (_token: string, id: string) => detail(game(id)));
  mocks.create.mockResolvedValue(detail(game('new')));
  mocks.deleteGame.mockResolvedValue({ status: 'deleted' });
  mocks.baipuLoad.mockResolvedValue({ board_size: 19, steps: STEPS, meta: {} });
  mocks.getMoves.mockResolvedValue(MOVES);
  mocks.getAlbum.mockResolvedValue({ sgf_content: '(;SZ[13];B[aa])' });
  mocks.getAlbums.mockResolvedValue({ items: [{
    id: 10, player_black: '库黑', player_white: '库白', black_rank: '', white_rank: '',
    event: '库赛事', display_event: '库赛事', display_player_black: '库黑', display_player_white: '库白', result: 'W+R', move_count: 1, date_played: '2026-07-15', board_size: 13,
    handicap: 0, komi: 7.5, rules: 'chinese', round_name: null,
  }], total: 1, page: 1, page_size: 10 });
  mocks.createReport.mockResolvedValue({ id: 99 });
  mocks.retryReport.mockResolvedValue({ id: 8 });
  mocks.refreshTasks.mockResolvedValue(undefined);
  mocks.hookResult = {
    tasks: [], queueSummary: null, reportStatesByGame: {}, loading: false, error: null,
    clearError: mocks.clearError, refresh: mocks.refreshTasks,
    createReport: mocks.createReport, retryReport: mocks.retryReport,
  };
});

describe('屏 19 · 列表与选中', () => {
  it('从 URL 读搜索词和页码,并默认选中第一行', async () => {
    renderPage('/kiosk/report?q=柯洁&page=2');
    await waitFor(() => expect(mocks.list).toHaveBeenCalledWith('token', {
      page: 2, page_size: 20, q: '柯洁', sort: 'created_at_desc',
    }));
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-selected', 'true'));
    expect(rows()[1]).toHaveAttribute('data-selected', 'false');
  });

  it('点另一行换选中,左栏跟着换那一局', async () => {
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    fireEvent.click(within(rows()[1]).getByRole('button', { name: /vs 柯洁/ }));
    await waitFor(() => expect(rows()[1]).toHaveAttribute('data-selected', 'true'));
    await waitFor(() => expect(mocks.get).toHaveBeenCalledWith('token', 'b'));
  });

  /**
   * N24 反例(2026-09-15 计划审查):盒上 GET /user-games/{id} 云端失败会退本机缓存,缓存没有也回 404。
   * 列表从云端读到、随后断网、点一局本机没缓存过的 ⇒ 预览 404。这条 404 证明不了「云端没有」,
   * 不许说「已经不在了」,也不印原文。变异验证:预览那处改用 requestFailureKind,这条红。
   */
  it('预览 404 只说「棋谱预览加载失败」,不说「已经不在了」、不印原文', async () => {
    mocks.get.mockRejectedValue(
      Object.assign(new Error('Request failed 404: {"detail":"Game not found"}'), { status: 404 }),
    );
    renderPage();
    expect(await screen.findByText('棋谱预览加载失败')).toBeInTheDocument();
    expect(screen.queryByText(/已经不在了/)).toBeNull();
    expect(screen.queryByText(/Request failed/)).toBeNull();
  });

  it('刷新后仍在的那一局保持选中,不跳回第一行', async () => {
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    fireEvent.click(within(rows()[1]).getByRole('button', { name: /vs 柯洁/ }));
    await waitFor(() => expect(rows()[1]).toHaveAttribute('data-selected', 'true'));
    mocks.list.mockResolvedValue(response([game('a'), game('b', { player_white: '柯洁', white_rank: '九段' })]));
    fireEvent.click(screen.getByRole('button', { name: '显示或收起历史搜索' }));
    await waitFor(() => expect(rows()[1]).toHaveAttribute('data-selected', 'true'));
  });

  it('搜索写进 URL、页码归 1;翻页把搜索词留着', async () => {
    renderPage('/kiosk/report?page=3');
    await waitFor(() => expect(rows()).toHaveLength(2));
    const box = screen.getByTestId('review-search');
    expect(box).toBeVisible();
    fireEvent.change(box, { target: { value: '  柯洁  ' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(screen.getByTestId('location')).toHaveTextContent('/kiosk/report?q=%E6%9F%AF%E6%B4%81'));
  });

  it('收起搜索会把搜索词一起撤掉 —— 不留一条看不见的过滤条件', async () => {
    renderPage('/kiosk/report?q=柯洁');
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(screen.getByTestId('review-search')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '显示或收起历史搜索' }));
    await waitFor(() => expect(screen.queryByTestId('review-search')).toBeNull());
    expect(screen.getByTestId('location')).toHaveTextContent('/kiosk/report');
    expect(screen.getByTestId('location')).not.toHaveTextContent('q=');
  });

  it('迟到的成功不覆盖最新那批结果', async () => {
    const stale = deferred<ReturnType<typeof response>>();
    mocks.list.mockReturnValueOnce(stale.promise);
    renderPage();
    const box = screen.getByTestId('review-search');
    fireEvent.change(box, { target: { value: '柯洁' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(rows()).toHaveLength(2));
    await act(async () => { stale.resolve(response([game('stale')])); });
    expect(rows()).toHaveLength(2);
  });

  it('迟到的失败不清掉最新结果,也不冒出一条过期的错', async () => {
    const stale = deferred<ReturnType<typeof response>>();
    mocks.list.mockReturnValueOnce(stale.promise);
    renderPage();
    const box = screen.getByTestId('review-search');
    fireEvent.change(box, { target: { value: '柯洁' } });
    fireEvent.keyDown(box, { key: 'Enter' });
    await waitFor(() => expect(rows()).toHaveLength(2));
    await act(async () => { stale.reject(new Error('过期')); });
    expect(rows()).toHaveLength(2);
    expect(screen.queryByText('过期')).toBeNull();
  });

  // 注意:盒上列表断网时 `user_games_list` 退本机缓存(200 + authority=local_cache),走不到这里;
  // 这条钉的是「分得出原因就说原因、不印原文」这根接线,不是盒上断网的真实路径。
  it('列表读不到时报错(分得出原因说原因,不印原文),重试能反复点', async () => {
    mocks.list.mockRejectedValueOnce(
      Object.assign(new Error('Request failed 503: {"detail":"Remote server unavailable"}'), { status: 503 }),
    );
    renderPage();
    expect(await screen.findByText('对局列表读不到')).toBeInTheDocument();
    expect(screen.getByText('云端暂时不可用')).toBeInTheDocument();
    expect(screen.queryByText(/Request failed/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    await waitFor(() => expect(rows()).toHaveLength(2));
  });

  /**
   * 回归钉子(P17):严格盒端 SSO 里 token 恒为 null。首帧的「正在读」原来按 `Boolean(token)` 判,
   * 盒上每次进屏都先闪一下「还没有下过的棋」。
   */
  it('盒上 token 为 null 但已登录:首帧就是「正在读」,不闪「还没有下过的棋」,列表照常拉', async () => {
    mocks.auth = { token: null, isAuthenticated: true, user: { username: '阿福' } };
    const frames = renderFirstFrame();
    expect(frames[0]).toContain('正在读你的对局');
    expect(frames[0]).not.toContain('还没有下过的棋');
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(mocks.list).toHaveBeenCalledWith(null, expect.objectContaining({ page: 1 }));
  });

  it('一局都没有时说的是「还没有下过的棋」,不是一片空白', async () => {
    mocks.list.mockResolvedValue(response([], 1, 0));
    renderPage();
    expect(await screen.findByText('还没有下过的棋')).toBeInTheDocument();
    expect(screen.queryAllByTestId('review-row')).toHaveLength(0);
  });
});

/**
 * 来源筛选(Fan 2026-08-26 裁定要补)。它是 27 屏改造前那一屏「对局历史」有、
 * 屏 19 没有的唯一一件东西 —— 那一屏这一轮删了(全仓没有任何入口)。
 *
 * 几何在 `tests/kiosk-shell-scroll.spec.ts`(真浏览器 1024×600 量:展开那条带子
 * 正好从列表里扣 54,和 `.has-search::before` 那个 +54 是同一个数)。
 * 这里守的是**口径**:筛出来的空不许说成「一局没下过」、看不见的筛选不许留着。
 */
/**
 * 组标题右端那个数**是谁数的**。
 *
 * 「本机 N 局」以前是句假话:盒子在线时列表和 `total` 来自云端(跨设备),
 * 只有断网那一档它才碰巧是真的 —— 而用户没有任何办法分辨自己看的是哪一档。
 * 后端那三档在 `tests/web_ui/test_user_games_authority.py`。
 */
describe('屏 19 · 这个数是谁数的', () => {
  it('云端那份说「共 N 局」—— 它是跨设备的总数,不是这台盒子的', async () => {
    mocks.list.mockResolvedValue({ ...response([game('a')], 1, 37), authority: 'cloud' });
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(1));
    const label = document.querySelector('.kiosk-section--grow .secval') as HTMLElement;
    expect(label).toHaveTextContent('共 37 局');
    expect(label).not.toHaveTextContent('本机');
  });

  it.each(['this_node', 'local_cache'] as const)('%s 说「本机 N 局」', async (authority) => {
    mocks.list.mockResolvedValue({ ...response([game('a')], 1, 3), authority });
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(1));
    expect(document.querySelector('.kiosk-section--grow .secval')).toHaveTextContent('本机 3 局');
  });

  it('老服务端不带这一格时退回「本机」——**不知道就说小的那个**', async () => {
    // 反过来(默认当成 cloud)的代价是不对称的:说小了用户会去找,说大了他不会。
    mocks.list.mockResolvedValue(response([game('a')], 1, 3));
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(1));
    const label = document.querySelector('.kiosk-section--grow .secval') as HTMLElement;
    expect(label).toHaveTextContent('本机 3 局');
    expect(label).not.toHaveTextContent('共');
  });

  it('搜索计数不声称全库完整,云端与否都不改口', async () => {
    mocks.list.mockResolvedValue({ ...response([game('a')], 1, 2), authority: 'cloud' });
    renderPage('/kiosk/report?q=柯洁');
    await waitFor(() => expect(rows()).toHaveLength(1));
    expect(document.querySelector('.kiosk-section--grow .secval')).toHaveTextContent('搜到 2 局');
  });
});

describe('屏 19 · 搜索与卡片信息', () => {
  it('只显示搜索栏,旧来源参数也不会偷偷筛选', async () => {
    renderPage('/kiosk/report?source=play_local');
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(screen.getByTestId('review-search')).toBeVisible();
    expect(screen.queryByTestId('review-source')).toBeNull();
    expect(mocks.list).toHaveBeenLastCalledWith('token', {
      page: 1, page_size: 20, q: undefined, sort: 'created_at_desc',
    });
  });

  it('卡片标明对局类型,并把结果写成「白中盘胜」「黑胜6.5子」', async () => {
    mocks.list.mockResolvedValue(response([
      game('free', { result: 'W+R' }),
      game('ranked', { game_type: 'ai_ladder_ranked', result: 'B+6.5' }),
      game('local', { source: 'play_local', player_black: '小明', player_white: '小红', result: 'W+R' }),
    ]));
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(3));
    expect(within(rows()[0]).getByText('自由对弈')).toBeInTheDocument();
    expect(within(rows()[0]).getByText('白中盘胜')).toBeInTheDocument();
    expect(within(rows()[1]).getByText('升降级对弈')).toBeInTheDocument();
    expect(within(rows()[1]).getByText('黑胜6.5子')).toBeInTheDocument();
    expect(within(rows()[2]).getByText('人人对弈')).toBeInTheDocument();
  });

  it('保留日文历史卡片原有的白中押し勝ち结果', async () => {
    mocks.language = 'jp';
    mocks.translations = {
      'review:white': '白', 'review:by_resign': '中押し', 'review:win': '勝ち',
      'result:white_win': '白勝', 'result:resign': '中押',
    };
    mocks.list.mockResolvedValue(response([game('jp', { result: 'W+R' })]));
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(1));
    expect(rows()[0].querySelector('.record-match__result')).toHaveTextContent('白中押し勝ち');
  });

  it('镜像显示同局职业、业余和级位,保留长姓名与缺失说明而不取当前账号等级', async () => {
    const black = '示例中文很长的棋手姓名';
    const white = 'Example Alexander Dinerchtein';
    mocks.list.mockResolvedValue(response([
      game('known', { player_black: black, player_white: white, black_rank: '9p', white_rank: '9d' }),
      game('unknown', { black_rank: null, white_rank: '6k' }),
    ]));
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    const players = rows()[0].querySelectorAll('.record-match__player');
    expect(players[0]).toHaveTextContent(`${black}九段`);
    expect(players[1]).toHaveTextContent(`业余9段${white}`);
    expect(within(rows()[0]).getByText(black)).toHaveAttribute('title', black);
    expect(within(rows()[0]).getByText(white)).toHaveAttribute('title', white);
    expect(within(rows()[1]).queryByLabelText('等级未记录')).not.toBeInTheDocument();
    expect(rows()[1].querySelectorAll('.record-match__rank')).toHaveLength(1);
    expect(rows()[1]).not.toHaveTextContent('未记录');
    expect(within(rows()[1]).getByText('6级')).toBeInTheDocument();
    await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(1));
  });
});

describe('屏 19 · 左栏(选中这一局)', () => {
  // ⚠️ **提子不在前端算。** 盘面是把 `/baipu/load` 每一步的 `removed[]` 原样播一遍得到的。
  // 哪天有人在前端补一份提子实现、或者把 `removed` 忘了播,这条就红。
  it('左栏那块盘是终局盘,被提的子不在上面', async () => {
    renderPage();
    await waitFor(() => expect(stones()).toHaveLength(2));
    expect(stoneAt('Q16')).toBeNull();
    expect(stoneAt('Q4')).toHaveAttribute('data-stone', 'w');
    expect(stoneAt('D16')).toHaveAttribute('data-stone', 'w');
  });

  it('SGF 详情先返回、终局回放稍后返回时仍应用盘面', async () => {
    const loaded = deferred<{ board_size: number; steps: typeof STEPS; meta: object }>();
    mocks.baipuLoad.mockReturnValue(loaded.promise);
    renderPage();
    await waitFor(() => expect(mocks.baipuLoad).toHaveBeenCalled());
    await act(async () => { loaded.resolve({ board_size: 19, steps: STEPS, meta: {} }); });
    await waitFor(() => expect(stones()).toHaveLength(2));
    expect(screen.getByRole('button', { name: '查看棋谱', exact: true })).toBeEnabled();
  });

  it('选择 B 后等待 B 回放时不显示 A 的盘面', async () => {
    const loaded = deferred<{ board_size: number; steps: typeof STEPS; meta: object }>();
    renderPage();
    await waitFor(() => expect(stones()).toHaveLength(2));
    mocks.baipuLoad.mockReturnValueOnce(loaded.promise);
    fireEvent.click(within(rows()[1]).getByRole('button', { name: /vs 柯洁/ }));
    await waitFor(() => expect(mocks.baipuLoad).toHaveBeenCalledTimes(2));
    expect(stones()).toHaveLength(0);
    expect(screen.getByRole('button', { name: '查看棋谱', exact: true })).toBeDisabled();
    await act(async () => { loaded.resolve({ board_size: 19, steps: STEPS, meta: {} }); });
    await waitFor(() => expect(stones()).toHaveLength(2));
    expect(screen.getByRole('button', { name: '查看棋谱', exact: true })).toBeEnabled();
  });

  it('谱铺不开时画空盘并说明,不摆一盘不是这一局的子当装饰', async () => {
    mocks.baipuLoad.mockRejectedValue(new Error('SGF 坏了'));
    renderPage();
    expect(await screen.findByText('这一局的谱读不出来')).toBeInTheDocument();
    expect(stones()).toHaveLength(0);
  });

  // 「没算过」和「算过了,准确率 0%」是两件事。三格拿 `未分析` 分开它们。
  it('没有报告时三格写「未分析」,不写 0%', async () => {
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(cellValue('准确率')).toBe('未分析');
    expect(cellValue('失误')).toBe('未分析');
    expect(cellValue('妙手')).toBe('未分析');
    expect(mocks.getMoves).not.toHaveBeenCalled();
  });

  it('有报告时三格是真数字(夹具不带 grade,走 gradedMoves 的退回规则)', async () => {
    mocks.hookResult = { ...mocks.hookResult, reportStatesByGame: { a: { completedNormal: task() } } };
    renderPage();
    await waitFor(() => expect(mocks.getMoves).toHaveBeenCalledWith('token', 41));
    await waitFor(() => expect(cellValue('失误')).toBe('1 手'));
    expect(cellValue('妙手')).toBe('1 手');
    expect(cellValue('准确率')).toMatch(/^\d+%$/);
  });

  // 判不出「你」的局(两人面对面下的、导进来的谱)不许挑一方冒充你。
  it('本地两人对局判不出「你」,同步行写明是按谁的视角算的', async () => {
    mocks.list.mockResolvedValue(response([game('a', {
      source: 'play_local', player_black: '小明', player_white: '小红', result: 'B+R',
    })]));
    renderPage();
    expect(await screen.findByText(/本地对局 · 两人 · 黑方视角/)).toBeInTheDocument();
    expect(screen.queryByText(/你\(/)).toBeNull();
  });
});

describe('屏 19 · 历史列表布局', () => {
  it('移除占空间的胜率区，保留选中对局和列表', async () => {
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-selected', 'true'));
    expect(screen.queryByText('这一局的胜率')).toBeNull();
    expect(rows()).toHaveLength(2);
  });
});

describe('屏 19 · 行的五种状态', () => {
  const withState = (state: Record<string, unknown>) => {
    mocks.hookResult = { ...mocks.hookResult, reportStatesByGame: { a: state } };
  };

  it('只跑了一档:状态标和左侧菜单查看报告', async () => {
    withState({ completedNormal: task() });
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'analyzed'));
    expect(within(rows()[0]).getByText('已分析')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /查看普通报告/ }));
    expect(mocks.navigate).toHaveBeenCalledWith('/kiosk/report/41');
  });

  it('左侧档位菜单区分标准已完成与精读未生成', async () => {
    withState({ completedNormal: task() });
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'analyzed'));
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /查看普通报告/ }));
    expect(mocks.navigate).toHaveBeenCalledWith('/kiosk/report/41');
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /生成深度报告/ }));
    expect(mocks.createReport).toHaveBeenCalledWith({ userGameId: 'a', reportType: 'deep', totalMoves: 187 });
  });

  // ⚠️ **报告按档发** —— 两档都跑完时一个「查看报告」指不了两个 id。
  // 上一版的 `ReportGameCard` 本来就是两个键,收成一个等于丢了一条路。
  it('两档都跑完:左侧菜单按档位查看不同报告', async () => {
    withState({ completedNormal: task(), completedDeep: task({ id: 88, report_type: 'deep' }) });
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'analyzed'));
    expect(within(rows()[0]).queryByRole('button', { name: '查看报告' })).toBeNull();
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /查看普通报告/ }));
    expect(mocks.navigate).toHaveBeenCalledWith('/kiosk/report/41');
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /查看深度报告/ }));
    expect(mocks.navigate).toHaveBeenCalledWith('/kiosk/report/88');
  });

  it('opens a previous completion while one historical task runs and another queues', async () => {
    withState({ completedNormal: task(), activeNormal: task({ id: 50, status: 'pending' }),
      activeDeep: task({ id: 51, report_type: 'deep', status: 'running', analyzed_moves: 94 }) });
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'running'));
    expect(rows()[0].querySelectorAll('.report-card-progress')).toHaveLength(1);
    expect(within(rows()[0]).getByText('深度报告 正在分析94/187')).toBeVisible();
    // List/task rows render before the effect selects the initial game for preview actions.
    await waitFor(() => {
      expect(rows()[0]).toHaveAttribute('data-selected', 'true');
      expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled();
    });
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    expect(screen.getByRole('button', { name: /分析中深度报告/ })).toBeDisabled();
    const open = screen.getByRole('button', { name: /查看普通报告/ });
    expect(open).toBeEnabled();
    fireEvent.click(open);
    expect(mocks.navigate).toHaveBeenCalledWith('/kiosk/report/41');
    expect(mocks.createReport).not.toHaveBeenCalled();
  });

  it('allows viewing a completed other tier while blocking new reports and retries', async () => {
    withState({ completedNormal: task(), activeDeep: task({ id: 42, report_type: 'deep', status: 'authorizing' }) });
    renderPage();
    fireEvent.click(await waitFor(() => {
      const menu = screen.getByRole('button', { name: '分析报告' });
      expect(menu).toBeEnabled();
      return menu;
    }));
    expect(screen.getByRole('button', { name: /分析中深度报告/ })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /查看普通报告/ }));
    expect(mocks.navigate).toHaveBeenCalledWith('/kiosk/report/41');
  });

  it.each(['missing', 'failed'] as const)('blocks the %s other tier while a report is running', async status => {
    withState({
      activeDeep: task({ id: 42, report_type: 'deep', status: 'running', analyzed_moves: 72, total_moves: 241 }),
      ...(status === 'failed' ? { failedNormal: task({ status: 'failed' }) } : {}),
    });
    renderPage();
    fireEvent.click(await waitFor(() => {
      const menu = screen.getByRole('button', { name: '分析报告' });
      expect(menu).toBeEnabled();
      return menu;
    }));
    expect(screen.getByRole('button', { name: /(?:重试|生成)普通报告/ })).toBeDisabled();
    expect(within(rows()[0]).getByText('深度报告 正在分析72/241')).toBeVisible();
  });

  it('正在分析:写到第几手了,没有按钮 —— 算完自己会变', async () => {
    withState({ activeNormal: task({ status: 'running', analyzed_moves: 31 }) });
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'running'));
    expect(within(rows()[0]).getByText('普通报告 正在分析31/187')).toBeInTheDocument();
    expect(rows()[0]).toHaveAttribute('data-has-running-report', 'true');
    expect(rows()[0].querySelectorAll('.report-card-progress')).toHaveLength(1);
    expect(within(rows()[0]).queryByRole('button', { name: '查看报告' })).toBeNull();
    expect(within(rows()[0]).queryByRole('button', { name: '继续分析' })).toBeNull();
  });

  it.each([
    {},
    { completedNormal: task() },
    { failedNormal: task({ status: 'failed', analyzed_moves: 0 }) },
    { activeNormal: task({ status: 'pending', analyzed_moves: 0 }) },
  ])('没有实际运行的报告时卡片占满整行: %j', async (state) => {
    withState(state);
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(rows()[0]).toHaveAttribute('data-has-running-report', 'false');
    expect(rows()[0].querySelector('.report-card-progress')).toBeNull();
  });

  it('排队任务在卡内明确写排队中，不冒充正在分析', async () => {
    withState({ activeNormal: task({ status: 'pending', analyzed_moves: 0 }) });
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(within(rows()[0]).getByText('排队中')).toBeVisible();
    expect(within(rows()[0]).queryByText(/正在分析/)).toBeNull();
  });

  it('一个档位运行、另一个排队时只展示正在分析的一档', async () => {
    withState({ activeNormal: task({ status: 'running', analyzed_moves: 31 }),
      activeDeep: task({ id: 42, report_type: 'deep', status: 'pending', analyzed_moves: 0 }) });
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(within(rows()[0]).getByText('普通报告 正在分析31/187')).toBeVisible();
    expect(within(rows()[0]).queryByText(/排队中/)).toBeNull();
    expect(rows()[0].querySelectorAll('.report-card-progress')).toHaveLength(1);
  });

  it('手数显示在卡片表头，棋手之间只保留对局结果', async () => {
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(rows()[0].querySelector('.personal-game-head')).toHaveTextContent('187 手');
    expect(rows()[0].querySelector('.record-match__result')).not.toHaveTextContent('187 手');
  });

  it('选中未分析行后从左侧菜单开始标准分析', async () => {
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    const second = rows()[1];

    fireEvent.click(within(second).getByRole('button', { name: /vs 柯洁/ }));
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /生成普通报告/ }));

    await waitFor(() => expect(second).toHaveAttribute('data-selected', 'true'));
    expect(mocks.createReport).toHaveBeenCalledWith({
      userGameId: 'b', reportType: 'normal', totalMoves: 187,
    });
  });

  // **「算了一半」既不是成功也不是失败**,它必须自己一档。后端没有「暂停」这个状态:
  // 跑了一半断掉的任务落在 failed 上、`analyzed_moves` 还留着,重试会从断点续算。
  it('只算到一半:保留进度并从档位菜单重试', async () => {
    withState({ failedNormal: task({ status: 'failed', analyzed_moves: 96 }) });
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'partial'));
    expect(within(rows()[0]).getByText('只算到 96/187')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /重试普通报告/ }));
    expect(mocks.retryReport).toHaveBeenCalledWith(41);
    expect(mocks.navigate).not.toHaveBeenCalled();       // 就地干活,不跳页
  });

  it('一手都没算成:说的是失败,给的是重试', async () => {
    withState({ failedNormal: task({ status: 'failed', analyzed_moves: 0 }) });
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'failed'));
    expect(within(rows()[0]).getByText('分析失败')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /重试普通报告/ }));
    expect(mocks.retryReport).toHaveBeenCalledWith(41);
  });

  // **判别位是「这局结束了没有」,不是「算不算分」** —— 半局的报告没意义,
  // 而且离线 KataGo 把残局算完再回去接着下是一条真作弊通道。
  // 计分局下完了照样该有报告(国象稿子明写两者进的是同一条复盘线)。
  // ⚠️ 这两条**都要先等到那一行真被选中**。两张档位卡按的是「**选中的那一局**」,
  // 没选中时它们本来就是灰的 —— 只等 `data-state` 的话:
  //  · 「按不了」那条会**空过**(灰的原因是没选中,和「未终局」毫无关系);
  //  · 「能分析」那条会**假红**(自动选中那一下的 setState 还没刷回来)。
  // 2026-08-26 撞上后者,而它的孪生兄弟正好是前者。**待测状态要写成前提,不能靠巧合。**
  const selectedRow = () => waitFor(() => expect(rows()[0]).toHaveAttribute('data-selected', 'true'));

  it('没下完的局标「未终局」,而且两张档位卡按不了', async () => {
    mocks.list.mockResolvedValue(response([game('a', { result: null, move_count: 22 })]));
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'unfinished'));
    await selectedRow();
    expect(within(rows()[0]).getByText('未终局')).toBeInTheDocument();
    // 那句话自己带着手数,后面不许再挂一段「22 手」—— 同一个数说两遍。
    expect(within(rows()[0]).getByText(/^下到第 22 手就退出了 · /)).toBeInTheDocument();
    expect(within(rows()[0]).queryByText(/就退出了 · 22 手/)).toBeNull();
    if (screen.getByRole('button', { name: '分析报告' }).getAttribute('aria-expanded') !== 'true') fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    expect(screen.getByRole('button', { name: /普通报告/ })).toBeDisabled();
    if (screen.getByRole('button', { name: '分析报告' }).getAttribute('aria-expanded') !== 'true') fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    expect(screen.getByRole('button', { name: /深度报告/ })).toBeDisabled();
  });

  // P14:导入的谱没写 RE 不是「没下完」。以前被标「未终局」、念成「下到第 187 手就退出了」、不给报告。
  it('导入的谱没写结果:标「未分析」、不说「就退出了」,两张档位卡能按', async () => {
    mocks.list.mockResolvedValue(response([game('a', { source: 'import', title: '老谱', result: null, move_count: 187 })]));
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'unanalyzed'));
    await selectedRow();
    expect(within(rows()[0]).getByText('未分析')).toBeInTheDocument();
    expect(within(rows()[0]).getByText(/^谱里没写结果 · 187 手/)).toBeInTheDocument();
    expect(within(rows()[0]).queryByText(/就退出了/)).toBeNull();
    if (screen.getByRole('button', { name: '分析报告' }).getAttribute('aria-expanded') !== 'true') fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    expect(screen.getByRole('button', { name: /普通报告/ })).not.toBeDisabled();
    if (screen.getByRole('button', { name: '分析报告' }).getAttribute('aria-expanded') !== 'true') fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /普通报告/ }));
    expect(mocks.createReport).toHaveBeenCalledWith({ userGameId: 'a', reportType: 'normal', totalMoves: 187 });
  });

  it('计分局下完了照样能分析 —— 挡的是没下完,不是算不算分', async () => {
    mocks.list.mockResolvedValue(response([game('a', { game_type: 'ai_ladder_ranked', result: 'W+R' })]));
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-state', 'unanalyzed'));
    await selectedRow();
    if (screen.getByRole('button', { name: '分析报告' }).getAttribute('aria-expanded') !== 'true') fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    expect(screen.getByRole('button', { name: /普通报告/ })).not.toBeDisabled();
    if (screen.getByRole('button', { name: '分析报告' }).getAttribute('aria-expanded') !== 'true') fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /普通报告/ }));
    expect(mocks.createReport).toHaveBeenCalledWith({ userGameId: 'a', reportType: 'normal', totalMoves: 187 });
  });

  it('行里念的是「你(黑)…」,而且计分局认得出来', async () => {
    mocks.list.mockResolvedValue(response([
      game('a', { result: 'B+R' }),
      game('b', { game_type: 'ai_ladder_ranked', result: 'W+2.5' }),
    ]));
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(within(rows()[0]).getByText(/你\(黑\)中盘胜/)).toBeInTheDocument();
    expect(within(rows()[1]).getByText(/升降级对弈/)).toBeInTheDocument();
    expect(within(rows()[1]).getByText(/你\(黑\)负 2.5/)).toBeInTheDocument();
  });
});

describe('屏 19 · 生成报告那一组', () => {
  it('两张档位卡对**选中的那一局**建任务', async () => {
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    fireEvent.click(within(rows()[1]).getByRole('button', { name: /vs 柯洁/ }));
    await waitFor(() => expect(rows()[1]).toHaveAttribute('data-selected', 'true'));
    if (screen.getByRole('button', { name: '分析报告' }).getAttribute('aria-expanded') !== 'true') fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /普通报告/ }));
    expect(mocks.createReport).toHaveBeenCalledWith({ userGameId: 'b', reportType: 'normal', totalMoves: 187 });
    if (screen.getByRole('button', { name: '分析报告' }).getAttribute('aria-expanded') !== 'true') fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: /深度报告/ }));
    expect(mocks.createReport).toHaveBeenCalledWith({ userGameId: 'b', reportType: 'deep', totalMoves: 187 });
  });

  it('一局都没有时分析报告入口不可用', async () => {
    mocks.list.mockResolvedValue(response([], 1, 0));
    renderPage();
    await screen.findByText('还没有下过的棋');
    expect(screen.getByRole('button', { name: '分析报告' })).toBeDisabled();
  });

  it('导入卡片打开职业棋谱库,Kiosk 不提供本地 SGF 入口', async () => {
    renderPage();
    const card = await screen.findByRole('button', { name: /导入棋谱复盘/ });
    expect(card).not.toBeDisabled();
    expect(screen.queryByText('即将上线')).toBeNull();
    fireEvent.click(card);
    expect(await screen.findByRole('dialog')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: '搜索棋谱库' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '从本地导入 SGF' })).not.toBeInTheDocument();
  });

  it('职业棋谱可以只存不分析', async () => {
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /导入棋谱复盘/ }));
    fireEvent.click(await screen.findByText('库赛事'));
    fireEvent.click(screen.getByRole('button', { name: '仅导入' }));
    await waitFor(() => expect(mocks.create).toHaveBeenCalled());
    expect(mocks.createReport).not.toHaveBeenCalled();
  });

  it('导入失败时错留在对话框里,职业棋谱选择保留', async () => {
    mocks.create.mockRejectedValueOnce(new Error('SGF 不合法'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /导入棋谱复盘/ }));
    const choice = await screen.findByRole('button', { name: /库赛事/ });
    fireEvent.click(choice);
    fireEvent.click(screen.getByRole('button', { name: '仅导入' }));
    // 没有 status 的错落 other ⇒ 只说「做什么没成」,不把 error.message 贴进对话框。
    expect(await screen.findByText('从棋谱库导入失败')).toBeInTheDocument();
    expect(screen.queryByText('SGF 不合法')).toBeNull();
    expect(choice).toHaveAttribute('aria-pressed', 'true');
  });

  // F1 回归钉子:`create` 成功之后 `createForGame` 再炸(典型是 402 积分不足),对局已经
  // 存上了 —— 不是「导入失败」。那条错已经由 `useReportTasks.createReport` 落到「生成报告」
  // 告警行,对话框这边不重复说、也不许留着等下一次误触发重复导入。
  it('对局已经存上、建报告失败时不说「导入失败」,对话框关掉,不会被重复导入', async () => {
    mocks.createReport.mockRejectedValueOnce(
      Object.assign(new Error('Request failed 402: {"detail":{"code":"insufficient_credits"}}'), { status: 402 }),
    );
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /导入棋谱复盘/ }));
    fireEvent.click(await screen.findByText('库赛事'));
    fireEvent.click(screen.getByRole('button', { name: '导入并生成普通报告' }));
    await waitFor(() => expect(mocks.createReport).toHaveBeenCalled());
    expect(mocks.create).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(screen.queryByText('从棋谱库导入失败')).toBeNull();
  });

  it('从棋谱库导入走的是同一条路 —— 把那一局复制进你自己的对局表', async () => {
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /导入棋谱复盘/ }));
    // 首击已直接进入可搜索的职业棋谱库。
    fireEvent.click(await screen.findByText('库赛事'));
    fireEvent.click(screen.getByRole('button', { name: '仅导入' }));
    await waitFor(() => expect(mocks.getAlbum).toHaveBeenCalledWith(10));
    await waitFor(() => expect(mocks.create).toHaveBeenCalled());
  });

  // 棋谱库在云端;今天 KifuAPI 抛的错不带 status ⇒ 分不出原因,只说前半句,不印原文。
  // kifu 赛道 T6 把它改抛 ApiError(status) 之后,这里自动能说「云端暂时不可用」(分类器只认数字 status)。
  it('从棋谱库导入失败:只说「从棋谱库导入失败」,不印原文,也不往下建对局', async () => {
    mocks.getAlbum.mockRejectedValueOnce(new Error('Request failed 503: {"detail":"Remote server unavailable"}'));
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: /导入棋谱复盘/ }));
    // 首击已直接进入可搜索的职业棋谱库。
    fireEvent.click(await screen.findByText('库赛事'));
    fireEvent.click(screen.getByRole('button', { name: '仅导入' }));
    expect(await screen.findByText('从棋谱库导入失败')).toBeInTheDocument();
    expect(screen.queryByText(/Request failed/)).toBeNull();
    expect(mocks.create).not.toHaveBeenCalled();
  });
});

describe('屏 19 · 删除', () => {
  it('每张可删除卡都有独立按钮，未选中卡取消或确认删除都不切换选中项', async () => {
    renderPage();
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-selected', 'true'));
    expect(document.querySelector('.personal-games-preview__delete')).toBeNull();
    for (const row of rows()) {
      const remove = within(row).getByRole('button', { name: '删除对局' });
      const select = within(row).getByRole('button', { pressed: row.dataset.selected === 'true' });
      expect(select).not.toContainElement(remove);
      expect(remove.parentElement).toBe(select.parentElement);
    }
    const getCalls = mocks.get.mock.calls.length;
    fireEvent.click(within(rows()[1]).getByRole('button', { name: '删除对局' }));
    expect(rows()[0]).toHaveAttribute('data-selected', 'true');
    fireEvent.click(within(screen.getByRole('dialog', { name: '确认删除' })).getByRole('button', { name: '取消' }));
    expect(mocks.deleteGame).not.toHaveBeenCalled();
    fireEvent.click(within(rows()[1]).getByRole('button', { name: '删除对局' }));
    fireEvent.click(within(screen.getByRole('dialog', { name: '确认删除' })).getByRole('button', { name: '删除对局' }));
    await waitFor(() => expect(mocks.deleteGame).toHaveBeenCalledExactlyOnceWith('token', 'b'));
    expect(rows()[0]).toHaveAttribute('data-selected', 'true');
    expect(mocks.get).toHaveBeenCalledTimes(getCalls);
  });

  it('棋谱库导入的职业棋局不显示删除，个人升降级对局显示删除', async () => {
    mocks.list.mockResolvedValue(response([
      game('library', { source: 'kifu_library' }),
      game('ranked', { game_type: 'ai_ladder_ranked' }),
    ]));
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-selected', 'true'));
    expect(within(rows()[0]).queryByRole('button', { name: '删除对局' })).toBeNull();
    fireEvent.click(within(rows()[1]).getByRole('button', { name: /升降级对弈/ }));
    await waitFor(() => expect(rows()[1]).toHaveAttribute('data-selected', 'true'));
    expect(within(rows()[1]).getByRole('button', { name: '删除对局' })).toBeVisible();
  });

  it('确认之后才删,删完重新拉列表', async () => {
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-selected', 'true'));
    fireEvent.click(within(rows()[0]).getByRole('button', { name: '删除对局' }));
    expect(mocks.deleteGame).not.toHaveBeenCalled();
    fireEvent.click(within(await screen.findByRole('dialog', { name: '确认删除' })).getByRole('button', { name: '删除对局' }));
    await waitFor(() => expect(mocks.deleteGame).toHaveBeenCalledWith('token', 'a'));
    await waitFor(() => expect(mocks.refreshTasks).toHaveBeenCalled());
  });

  it('删除失败时说出来,并且留在原地', async () => {
    mocks.deleteGame.mockRejectedValueOnce(new Error('删不掉'));
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    await waitFor(() => expect(rows()[0]).toHaveAttribute('data-selected', 'true'));
    fireEvent.click(within(rows()[0]).getByRole('button', { name: '删除对局' }));
    fireEvent.click(within(await screen.findByRole('dialog', { name: '确认删除' })).getByRole('button', { name: '删除对局' }));
    expect(await screen.findByText('删除对局失败')).toBeInTheDocument();
    expect(screen.queryByText('删不掉')).toBeNull();
    expect(rows()).toHaveLength(2);
  });
});

describe('屏 19 · 报告任务出错怎么说', () => {
  // R5 防御半:计费闸开闸后,创建报告会被 402 insufficient_credits 拒收(今天闸关着)。
  it('被 402 积分不足拒收:告警行说「积分不足」,不把 JSON 原文贴上屏', async () => {
    mocks.hookResult = {
      ...mocks.hookResult,
      error: 'Request failed 402: {"detail":{"code":"insufficient_credits","need":125,"have":0}}',
      errorKind: 'no_credits',
    };
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(document.querySelector('.rverr')).toHaveTextContent('积分不足');
    expect(screen.queryByText(/Request failed/)).toBeNull();
  });

  it('分不出原因时说一句笼统的,也不印原文', async () => {
    mocks.hookResult = { ...mocks.hookResult, error: 'Request failed 409: report already exists', errorKind: 'other' };
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(document.querySelector('.rverr')).toHaveTextContent('报告任务出错了');
    expect(screen.queryByText(/Request failed/)).toBeNull();
  });

  // F4 回归钉子:`not_found` 的 `failureReason` 是「已经不在了」,不带主语 —— 单独当告警行会
  // 变成一句没头没尾的「已经不在了」。前缀要恒在,原因分得出来就接在后面。
  it('列表 404 时告警行说「报告任务出错了 · 已经不在了」,不是光秃秃一句', async () => {
    mocks.hookResult = {
      ...mocks.hookResult,
      error: 'Request failed 404: {"detail":"not found"}',
      errorKind: 'not_found',
    };
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    expect(document.querySelector('.rverr')).toHaveTextContent('报告任务出错了 · 已经不在了');
  });
});

describe('屏 19 · 不碰实体盘', () => {
  // 复盘看的是存下来的谱,和摄像头、灯没有任何关系。这条守的是「别顺手把硬件叫醒」——
  // 2G 内存的盒子上,视觉一起来服务就开始换页。
  it('整屏跑一遍,视觉和 LED 的接口一次都没调过', async () => {
    const vision = vi.spyOn(API, 'visionStatus');
    const ledPoint = vi.spyOn(LedAPI, 'point');
    const ledPoints = vi.spyOn(LedAPI, 'points');
    const ledClear = vi.spyOn(LedAPI, 'clear');
    mocks.hookResult = { ...mocks.hookResult, reportStatesByGame: { a: { completedNormal: task() } } };
    renderPage();
    await waitFor(() => expect(rows()).toHaveLength(2));
    await waitFor(() => expect(mocks.getMoves).toHaveBeenCalled());
    fireEvent.click(within(rows()[1]).getByRole('button', { name: /vs 柯洁/ }));
    await waitFor(() => expect(mocks.get).toHaveBeenCalledWith('token', 'b'));
    expect(vision).not.toHaveBeenCalled();
    expect(ledPoint).not.toHaveBeenCalled();
    expect(ledPoints).not.toHaveBeenCalled();
    expect(ledClear).not.toHaveBeenCalled();
  });
});

describe('屏 19 · 用户主动生成的额度引导', () => {
  const copy = {
    'membership:report_insufficient_title': '报告额度不足',
    'membership:report_insufficient_body': '当前可用额度不足，报告尚未开始。你可以查看会员权益或充值积分。',
    'membership:report_access_title': '暂时无法生成报告',
    'membership:report_access_body': '报告尚未开始，请查看账户状态后重试。',
    'membership:report_view_membership': '会员与充值',
    'membership:report_access_account': '查看账户',
  };
  beforeEach(() => {
    Object.assign(mocks.translations, copy);
    mocks.clearError.mockReset();
  });

  async function selectReport(label = /生成普通报告/) {
    await waitFor(() => expect(screen.getByRole('button', { name: '分析报告' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: '分析报告' }));
    fireEvent.click(screen.getByRole('button', { name: label }));
  }

  it.each([
    ['normal', 402, 'insufficient_credits', '报告额度不足'],
    ['deep', 403, 'verification_required', '暂时无法生成报告'],
  ] as const)('%s 报告拒收后取消只关引导、清旧错误且不重复请求', async (tier, status, code, title) => {
    const request = deferred<never>();
    mocks.createReport.mockReturnValueOnce(request.promise);
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    const view = renderPage();
    await selectReport(tier === 'normal' ? /生成普通报告/ : /生成深度报告/);
    mocks.hookResult = { ...mocks.hookResult, error: '请先完成登录验证后重试', billingError: true };
    mocks.clearError.mockImplementation(() => {
      mocks.hookResult = { ...mocks.hookResult, error: null, billingError: false };
    });
    await act(async () => { request.reject(new ApiError(status, code, { code })); });
    expect(await screen.findByRole('dialog', { name: title })).toBeInTheDocument();
    expect(mocks.clearError).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole('button', { name: '取消' }));
    view.refresh();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByText('请先完成登录验证后重试')).toBeNull();
    expect(mocks.createReport).toHaveBeenCalledTimes(1);
    expect(mocks.retryReport).not.toHaveBeenCalled();
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });

  it('失败报告重试遇到资格拒收，主按钮只导航到账户', async () => {
    mocks.hookResult.reportStatesByGame = { a: { failedNormal: task({ status: 'failed' }) } };
    mocks.retryReport.mockRejectedValueOnce(new ApiError(403, 'verification_required', { code: 'verification_required' }));
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    renderPage();
    await selectReport(/重试普通报告/);
    const dialog = await screen.findByRole('dialog', { name: '暂时无法生成报告' });
    expect(dialog).toHaveTextContent(copy['membership:report_access_body']);
    expect(dialog).not.toHaveTextContent('充值');
    fireEvent.click(within(dialog).getByRole('button', { name: '查看账户' }));
    expect(mocks.navigate).toHaveBeenCalledExactlyOnceWith('/kiosk/membership');
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(mocks.retryReport).toHaveBeenCalledExactlyOnceWith(41);
    expect(mocks.createReport).not.toHaveBeenCalled();
    expect(fetchSpy).not.toHaveBeenCalled();
    fetchSpy.mockRestore();
  });

  it.each([401, 503])('%s 保留原有错误，不打开账户引导', async status => {
    mocks.createReport.mockRejectedValueOnce(new ApiError(status, 'unavailable'));
    renderPage();
    await selectReport();
    await act(async () => {});
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(mocks.clearError).not.toHaveBeenCalled();
  });

  it('正常报价仍由用户确认', async () => {
    const confirmQuote = vi.fn().mockResolvedValue(undefined);
    mocks.hookResult = { ...mocks.hookResult, pendingQuote: { quote: {
      kind: 'report', source: 'membership', wallet_max_display_points: '0.50',
    } as BillingQuote }, confirmQuote };
    renderPage();
    expect(screen.getByTestId('consumption-quote')).toBeInTheDocument();
    expect(screen.queryByRole('dialog', { name: '报告额度不足' })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '确认并开始' }));
    expect(confirmQuote).toHaveBeenCalledOnce();
  });

  it.each(['identity', 'status'] as const)('%s 切换后旧请求的迟到失败不弹给当前用户', async change => {
    const request = deferred<never>();
    mocks.createReport.mockReturnValueOnce(request.promise);
    const view = renderPage();
    await selectReport();
    mocks.auth = { ...mocks.auth, ...(change === 'identity' ? { identityKey: 'user:b' } : { status: 'guest' as const, isAuthenticated: false }) };
    view.refresh();
    await act(async () => { request.reject(new ApiError(402, 'insufficient_credits')); });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(mocks.clearError).not.toHaveBeenCalled();
  });

  it('身份切换关闭已打开的引导', async () => {
    mocks.createReport.mockRejectedValueOnce(new ApiError(402, 'insufficient_credits'));
    const view = renderPage();
    await selectReport();
    expect(await screen.findByRole('dialog', { name: '报告额度不足' })).toBeInTheDocument();
    mocks.auth = { ...mocks.auth, identityKey: 'user:b' };
    view.refresh();
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});
