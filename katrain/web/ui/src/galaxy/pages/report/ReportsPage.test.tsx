import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { GameNavigationProvider } from '../../context/GameNavigationContext';
import { SettingsProvider } from '../../../context/SettingsContext';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { ReportQueueSummary, ReportTaskSummary } from '../../../api/reportApi';
import { buildReportStatesByGame } from '../../../features/report/reportModel';

import ReportsPage from './ReportsPage';

const playSound = vi.hoisted(() => vi.fn());
vi.mock('../../../hooks/useSound', () => ({ useSound: () => ({ play: playSound }) }));
const mockUserGamesList = vi.fn();
const mockUserGamesGet = vi.fn();
const mockUserGamesCreate = vi.fn();
const mockUserGamesDelete = vi.fn();
const mockCreateReport = vi.fn();
const mockRetryReport = vi.fn();
const mockTaskRefresh = vi.fn();
const mockClearTaskError = vi.fn();
const mockKifuGetAlbums = vi.fn();
const mockKifuGetAlbum = vi.fn();

/* 登录态做成可变 fixture（与本文件里 `reportTasksFixture` 同一手法），
   好让底下的「未登录支」那个 describe 把它翻过去 —— 迁到 `BoardPageShell`
   之后未登录支不再是一块光秃秃的 Alert，它有自己的壳和一个登录键。 */
let authFixture: { token: string | null; isAuthenticated: boolean; user: { id: number; username: string } | null };

function setAuth(authenticated: boolean) {
  authFixture = authenticated
    ? { token: 'token', isAuthenticated: true, user: { id: 1, username: 'reporter' } }
    : { token: null, isAuthenticated: false, user: null };
}
setAuth(true);

vi.mock('../../../context/AuthContext', () => ({
  useAuth: () => authFixture,
}));

vi.mock('../../../api/userGamesApi', () => ({
  UserGamesAPI: {
    list: (...args: unknown[]) => mockUserGamesList(...args),
    get: (...args: unknown[]) => mockUserGamesGet(...args),
    create: (...args: unknown[]) => mockUserGamesCreate(...args),
    delete: (...args: unknown[]) => mockUserGamesDelete(...args),
  },
}));

let reportTasksFixture: {
  tasks: ReportTaskSummary[];
  queueSummary: ReportQueueSummary | null;
  reportStatesByGame: ReturnType<typeof buildReportStatesByGame>;
  loading: boolean;
  error: string | null;
};

function setReportTasks(tasks: ReportTaskSummary[], queueSummary: ReportQueueSummary | null = null) {
  reportTasksFixture = {
    tasks,
    queueSummary,
    reportStatesByGame: buildReportStatesByGame(tasks),
    loading: false,
    error: null,
  };
}

vi.mock('../../../features/report/useReportTasks', () => ({
  useReportTasks: () => ({
    ...reportTasksFixture,
    createReport: mockCreateReport,
    retryReport: mockRetryReport,
    refresh: mockTaskRefresh,
    clearError: mockClearTaskError,
  }),
}));

vi.mock('../../../api/kifuApi', () => ({
  KifuAPI: {
    getAlbums: (...args: unknown[]) => mockKifuGetAlbums(...args),
    getAlbum: (...args: unknown[]) => mockKifuGetAlbum(...args),
  },
}));

vi.mock('../../../components/live/LiveBoard', () => ({
  default: () => <div data-testid="mock-live-board">Live Board</div>,
}));

vi.mock('../../../components/live/PlaybackBar', () => ({
  default: ({ onMoveChange }: { onMoveChange: (move: number) => void }) => <div data-testid="mock-playback-bar">Playback Bar<button onClick={() => onMoveChange(1)}>preview previous</button><button onClick={() => onMoveChange(2)}>preview pass</button></div>,
}));

const gameSummary = {
  id: 'game-1',
  user_id: 1,
  title: 'Report Game',
  player_black: 'Black',
  player_white: 'White',
  result: null,
  board_size: 19,
  rules: 'chinese',
  komi: 7.5,
  move_count: 2,
  source: 'import',
  category: 'game',
  game_type: null,
  event: null,
  game_date: null,
  created_at: null,
  updated_at: null,
};

const gameDetail = {
  ...gameSummary,
  sgf_content: '(;FF[4]SZ[19]PB[Black]PW[White];B[pd];W[dp])',
};

// 页头改用共享的 `ContentPageHeader`（spec §2.4：左上角箭头图标键 + 标题），它经由
// `ModulePlate` 读 `GameNavigationContext`。生产里 provider 挂在 `MainLayout` 上、
// 覆盖全部 galaxy 路由，所以这里补的是**测试的装配**，不是生产缺口。
describe('ReportsPage', () => {
  beforeEach(() => {
    playSound.mockClear();
    setAuth(true);
    mockUserGamesList.mockReset();
    mockUserGamesGet.mockReset();
    mockUserGamesCreate.mockReset();
    mockUserGamesDelete.mockReset();
    mockCreateReport.mockReset();
    mockRetryReport.mockReset();
    mockTaskRefresh.mockReset();
    mockClearTaskError.mockReset();
    mockKifuGetAlbums.mockReset();
    mockKifuGetAlbum.mockReset();

    mockUserGamesList.mockResolvedValue({
      items: [gameSummary],
      total: 1,
      page: 1,
      page_size: 12,
    });
    mockUserGamesGet.mockResolvedValue(gameDetail);
    setReportTasks([], { pending: 0, running: 0, completed: 0, failed: 0 });
    mockCreateReport.mockResolvedValue(undefined);
    mockRetryReport.mockResolvedValue(undefined);
    mockTaskRefresh.mockResolvedValue(undefined);
    mockKifuGetAlbums.mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 10,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('sounds explicit saved-game replay once while load, repeated cursor and pass stay silent', async () => {
    mockUserGamesGet.mockResolvedValue({ ...gameDetail, sgf_content: '(;SZ[19];B[dd];W[];B[pp])' });
    render(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    await screen.findByTestId('mock-live-board');
    expect(playSound).not.toHaveBeenCalled();
    fireEvent.click(screen.getByText('preview previous'));
    expect(playSound).toHaveBeenCalledExactlyOnceWith('stone');
    fireEvent.click(screen.getByText('preview previous'));
    fireEvent.click(screen.getByText('preview pass'));
    expect(playSound).toHaveBeenCalledTimes(1);
  });

  it('renders report list and preview shell', async () => {
    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('History games')).toBeInTheDocument();
    });

    await waitFor(() => {
      expect(screen.getByTestId('mock-live-board')).toBeInTheDocument();
    });

    expect(screen.getAllByText('Report Game').length).toBeGreaterThan(0);
    expect(screen.getByTestId('mock-playback-bar')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Import game' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Analysis report' })).toBeInTheDocument();
    expect(screen.getByPlaceholderText('Search by player, title, or event')).toBeInTheDocument();
  });

  it('opens local import dialog from the import menu', async () => {
    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Import game' })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: 'Import game' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Import local SGF' }));

    expect(screen.getByRole('dialog', { name: 'Import local SGF' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Import only' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Import & generate normal report' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Import & generate deep report' })).toBeInTheDocument();
  });

  it('opens report-type menu below the selected preview', async () => {
    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Analysis report' })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));

    expect(screen.getByTestId('report-game-card').querySelector('button')).toHaveAttribute('aria-label', 'Delete game');
    expect(within(screen.getByTestId('reports-preview-actions')).getByRole('button', { name: 'Analysis report', hidden: true })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: 'Generate Normal report' })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: 'Generate Advanced report' })).toBeInTheDocument();
  });

  it('imports sgf and immediately creates a normal report', async () => {
    mockUserGamesCreate.mockResolvedValue({
      ...gameDetail,
      id: 'game-2',
      title: 'Imported Game',
    });
    mockCreateReport.mockResolvedValue({
      id: 11,
      user_game_id: 'game-2',
      status: 'pending',
      report_type: 'normal',
      total_moves: 2,
      analyzed_moves: 0,
      requested_visits: 500,
    });

    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Import game' })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: 'Import game' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Import local SGF' }));
    fireEvent.change(screen.getByLabelText('Title'), {
      target: { value: 'Imported Game' },
    });
    fireEvent.change(screen.getByLabelText('SGF Content'), {
      target: { value: '(;FF[4]SZ[19]PB[Black]PW[White];B[pd];W[dp])' },
    });
    fireEvent.click(screen.getByRole('button', { name: 'Import & generate normal report' }));

    await waitFor(() => {
      expect(mockUserGamesCreate).toHaveBeenCalledTimes(1);
      expect(mockCreateReport).toHaveBeenCalledTimes(1);
    });

    expect(mockCreateReport).toHaveBeenCalledWith({
      userGameId: 'game-2',
      reportType: 'normal',
      totalMoves: 2,
    });
  });

  it('imports a game from the kifu library', async () => {
    mockKifuGetAlbums.mockResolvedValue({
      items: [
        {
          id: 9,
          player_black: 'Alpha',
          player_white: 'Beta',
          black_rank: null,
          white_rank: null,
          event: 'Library Cup', display_event: 'Library Cup', display_player_black: 'Alpha', display_player_white: 'Beta',
          result: 'B+R',
          rules: 'chinese',
          date_played: '2026-04-10',
          komi: 7.5,
          handicap: 0,
          board_size: 19,
          round_name: null,
          move_count: 2,
        },
      ],
      total: 1,
      page: 1,
      page_size: 10,
    });
    mockKifuGetAlbum.mockResolvedValue({
      id: 9,
      player_black: 'Alpha',
      player_white: 'Beta',
      black_rank: null,
      white_rank: null,
      event: 'Library Cup', display_event: 'Library Cup', display_player_black: 'Alpha', display_player_white: 'Beta',
      result: 'B+R',
      rules: 'chinese',
      date_played: '2026-04-10',
      komi: 7.5,
      handicap: 0,
      board_size: 19,
      round_name: null,
      move_count: 2,
      place: null,
      source: 'library',
      sgf_content: '(;FF[4]SZ[19]PB[Alpha]PW[Beta];B[pd];W[dp])',
    });
    mockUserGamesCreate.mockResolvedValue({
      ...gameDetail,
      id: 'game-3',
      title: 'Library Cup',
      player_black: 'Alpha',
      player_white: 'Beta',
      event: 'Library Cup', display_event: 'Library Cup', display_player_black: 'Alpha', display_player_white: 'Beta',
      game_date: '2026-04-10',
      sgf_content: '(;FF[4]SZ[19]PB[Alpha]PW[Beta];B[pd];W[dp])',
    });

    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Import game' })).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: 'Import game' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Import from library' }));

    await waitFor(() => {
      expect(screen.getByText('Library Cup')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole('button', { name: 'Import only' }));

    await waitFor(() => {
      expect(mockKifuGetAlbum).toHaveBeenCalledWith(9);
      expect(mockUserGamesCreate).toHaveBeenCalledTimes(1);
    });

    expect(mockUserGamesCreate).toHaveBeenCalledWith('token', expect.objectContaining({
      source: 'kifu_library',
      event: 'Library Cup',
      player_black: 'Alpha',
      player_white: 'Beta',
    }));
  });

  it('renders progressive task snapshots supplied by the shared hook', async () => {
    const runningTask: ReportTaskSummary = {
      id: 11,
      user_game_id: 'game-1',
      status: 'running',
      report_type: 'normal',
      total_moves: 2,
      analyzed_moves: 0,
      requested_visits: 500,
    };
    setReportTasks([runningTask]);

    const { rerender } = render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );
    await waitFor(() => expect(document.querySelector('.report-card-progress')).toHaveStyle({ width: '0%' }));

    setReportTasks([{ ...runningTask, analyzed_moves: 1 }]);
    rerender(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    expect(document.querySelector('.report-card-progress')).toHaveStyle({ width: '50%' });

    setReportTasks([{ ...runningTask, analyzed_moves: 2 }]);
    rerender(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    expect(document.querySelector('.report-card-progress')).toHaveStyle({ width: '100%' });
  });

  it('views the paid completion while a new same-tier task is running', async () => {
    function LocationProbe() { return <div data-testid="report-location">{useLocation().pathname}</div>; }
    setReportTasks([
      {
        id: 7,
        user_game_id: 'game-1',
        status: 'completed',
        report_type: 'normal',
        total_moves: 2,
        analyzed_moves: 2,
        requested_visits: 500,
        billing_version: 'v1',
        operation_id: 71,
        authorization_operation_id: 71,
        operation_status: 'committed',
      },
      {
        id: 8,
        user_game_id: 'game-1',
        status: 'running',
        report_type: 'normal',
        total_moves: 2,
        analyzed_moves: 1,
        requested_visits: 500,
      },
    ]);

    render(<MemoryRouter><GameNavigationProvider><ReportsPage /><LocationProbe /></GameNavigationProvider></MemoryRouter>);

    expect(await screen.findByText('Normal report Analyzing 1/2')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    expect(screen.getByRole('menuitem', { name: 'Generate Advanced report' })).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(screen.getByRole('menuitem', { name: 'View Normal report' }));
    expect(screen.getByTestId('report-location')).toHaveTextContent('/report/7');
  });

  it('skips an unsettled historical completion when the tier is running', async () => {
    const summary = { user_game_id: 'game-1', report_type: 'normal', total_moves: 2, requested_visits: 500 } as const;
    function LocationProbe() { return <div data-testid="report-location">{useLocation().pathname}</div>; }
    setReportTasks([
      { ...summary, id: 7, status: 'completed', analyzed_moves: 2 },
      { ...summary, id: 8, status: 'completed', analyzed_moves: 2, billing_version: 'v1',
        operation_id: 81, authorization_operation_id: 81, operation_status: 'reserved' },
      { ...summary, id: 9, status: 'running', analyzed_moves: 1 },
    ]);
    render(<MemoryRouter><GameNavigationProvider><ReportsPage /><LocationProbe /></GameNavigationProvider></MemoryRouter>);
    expect(await screen.findByText('Normal report Analyzing 1/2')).toBeVisible();
    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'View Normal report' }));
    expect(screen.getByTestId('report-location')).toHaveTextContent('/report/7');
  });

  it('views a completed ordinary report while the advanced menu item remains disabled', async () => {
    function LocationProbe() { return <div data-testid="report-location">{useLocation().pathname}</div>; }
    setReportTasks([
      { id: 31, user_game_id: 'game-1', status: 'completed', report_type: 'normal', total_moves: 2, analyzed_moves: 2, requested_visits: 500 },
      { id: 32, user_game_id: 'game-1', status: 'running', report_type: 'deep', total_moves: 2, analyzed_moves: 2, requested_visits: 2000 },
    ]);
    render(<MemoryRouter><GameNavigationProvider><ReportsPage /><LocationProbe /></GameNavigationProvider></MemoryRouter>);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Analysis report' })).toBeEnabled());
    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    expect(screen.getByRole('menuitem', { name: 'Generating Advanced report' })).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(screen.getByRole('menuitem', { name: 'View Normal report' }));
    expect(screen.getByTestId('report-location')).toHaveTextContent('/report/31');
    expect(mockCreateReport).not.toHaveBeenCalled();
    expect(mockRetryReport).not.toHaveBeenCalled();
  });

  it('shows pending wording when a report is queued behind concurrency limit', async () => {
    setReportTasks([
      {
        id: 9,
        user_game_id: 'game-1',
        status: 'pending',
        report_type: 'deep',
        total_moves: 0,
        analyzed_moves: 0,
        requested_visits: 2000,
      },
    ]);

    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Advanced report Queued')).toBeInTheDocument();
    });

    expect(screen.queryByText('Deep Generating')).not.toBeInTheDocument();
    expect(document.querySelector('.report-card-progress')).toBeNull();
  });

  it('deletes a game after confirmation and refreshes the list', async () => {
    mockUserGamesDelete.mockResolvedValue({ status: 'ok' });

    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Delete game' })).toBeInTheDocument();
    });
    expect(within(screen.getByTestId('report-game-card')).getByRole('button', { name: 'Delete game' })).toBeInTheDocument();
    expect(within(screen.getByTestId('reports-preview-title')).queryByRole('button', { name: 'Delete game' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Delete game' }));

    expect(screen.getByText('Confirm deletion')).toBeInTheDocument();
    expect(screen.getByText('This will permanently delete the game and all associated analysis data. Are you sure?')).toBeInTheDocument();

    const callsBefore = mockUserGamesList.mock.calls.length;

    mockUserGamesList.mockResolvedValue({
      items: [],
      total: 0,
      page: 1,
      page_size: 12,
    });

    fireEvent.click(screen.getByRole('button', { name: 'Delete game' }));

    await waitFor(() => {
      expect(mockUserGamesDelete).toHaveBeenCalledWith('token', 'game-1');
    });

    await waitFor(() => {
      expect(mockUserGamesList.mock.calls.length).toBeGreaterThan(callsBefore);
    });
    expect(mockTaskRefresh).toHaveBeenCalled();
  });

  it('offers deletion on every eligible card and confirms the unselected target without selecting it', async () => {
    const other = { ...gameSummary, id: 'game-2', title: 'Other game' };
    mockUserGamesList.mockResolvedValue({ items: [gameSummary, other], total: 2, page: 1, page_size: 12 });
    mockUserGamesDelete.mockResolvedValue({ status: 'ok' });
    render(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    await waitFor(() => expect(screen.getAllByTestId('report-game-card')).toHaveLength(2));
    const [selected, unselected] = screen.getAllByTestId('report-game-card');
    await waitFor(() => expect(within(selected).getByRole('button', { pressed: true })).toBeInTheDocument());
    expect(within(selected).getByRole('button', { name: 'Delete game' })).toBeVisible();
    const deleteOther = within(unselected).getByRole('button', { name: 'Delete game' });
    const getCalls = mockUserGamesGet.mock.calls.length;
    fireEvent.click(deleteOther);
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }));
    expect(mockUserGamesDelete).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(within(unselected).getByRole('button', { pressed: false })).toBeInTheDocument();
    fireEvent.click(deleteOther);
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Delete game' }));
    await waitFor(() => expect(mockUserGamesDelete).toHaveBeenCalledExactlyOnceWith('token', 'game-2'));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(within(selected).getByRole('button', { pressed: true })).toBeInTheDocument();
    expect(mockUserGamesGet).toHaveBeenCalledTimes(getCalls);
  });

  it('does not offer deletion for a game imported from the kifu library', async () => {
    mockUserGamesList.mockResolvedValue({ items: [{ ...gameSummary, source: 'kifu_library' }], total: 1, page: 1, page_size: 12 });

    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => expect(screen.getByText('Report Game')).toBeInTheDocument());
    expect(screen.queryByRole('button', { name: 'Delete game' })).not.toBeInTheDocument();
  });

  it('retries failed tasks from the selected preview menu', async () => {
    setReportTasks([
      {
        id: 15,
        user_game_id: 'game-1',
        status: 'failed',
        report_type: 'normal',
        total_moves: 2,
        analyzed_moves: 1,
        requested_visits: 500,
      },
    ], { pending: 0, running: 0, completed: 0, failed: 1 });

    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByRole('button', { name: 'Analysis report' })).toBeEnabled();
    });

    expect(screen.getByText('1 failed')).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Retry Normal report' }));

    await waitFor(() => {
      expect(mockRetryReport).toHaveBeenCalledWith(15);
    });
  });

  it('displays queue summary chips and multiple task states simultaneously', async () => {
    const game2 = { ...gameSummary, id: 'game-2', title: 'Game Two' };
    const game3 = { ...gameSummary, id: 'game-3', title: 'Game Three' };
    mockUserGamesList.mockResolvedValue({
      items: [gameSummary, game2, game3],
      total: 3,
      page: 1,
      page_size: 12,
    });
    setReportTasks([
      { id: 20, user_game_id: 'game-1', status: 'running', report_type: 'normal', total_moves: 10, analyzed_moves: 5, requested_visits: 500 },
      { id: 21, user_game_id: 'game-2', status: 'pending', report_type: 'deep', total_moves: 0, analyzed_moves: 0, requested_visits: 2000 },
      { id: 22, user_game_id: 'game-3', status: 'failed', report_type: 'normal', total_moves: 8, analyzed_moves: 3, requested_visits: 500 },
      { id: 23, user_game_id: 'game-3', status: 'completed', report_type: 'deep', total_moves: 8, analyzed_moves: 8, requested_visits: 2000 },
    ], { pending: 1, running: 1, completed: 1, failed: 1 });

    render(
      <MemoryRouter><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    // Queue summary chips
    await waitFor(() => {
      expect(screen.getByText('1 running')).toBeInTheDocument();
    });
    expect(screen.getByText('1 queued')).toBeInTheDocument();
    expect(screen.getByText('1 failed')).toBeInTheDocument();

    // Game 1: running progress
    expect(screen.getByText('Normal report Analyzing 5/10')).toBeVisible();
    expect(document.querySelector('.report-card-progress')).toHaveStyle({ width: '50%' });

    // Game 2: pending
    expect(screen.getByText('Advanced report Queued')).toBeInTheDocument();

    // Game 3: failed normal + completed deep
    const thirdCard = screen.getAllByTestId('report-game-card')[2];
    expect(within(thirdCard).getByRole('button', { name: 'Delete game' })).toBeInTheDocument();
    fireEvent.click(within(thirdCard).getByRole('button', { pressed: false }));
    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    expect(screen.getByRole('menuitem', { name: 'Retry Normal report' })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: 'View Advanced report' })).toBeInTheDocument();
  });

  it('reads search and pagination from the URL and preserves search while paging', async () => {
    mockUserGamesList.mockResolvedValue({ items: [gameSummary], total: 25, page: 2, page_size: 12 });

    render(
      <MemoryRouter initialEntries={['/report?q=Alpha&page=2']}><GameNavigationProvider>
        <ReportsPage />
      </GameNavigationProvider></MemoryRouter>,
    );

    await waitFor(() => {
      expect(mockUserGamesList).toHaveBeenCalledWith('token', expect.objectContaining({
        page: 2,
        q: 'Alpha',
      }));
    });
    expect(screen.getByPlaceholderText('Search by player, title, or event')).toHaveValue('Alpha');

    fireEvent.click(screen.getByRole('button', { name: 'Go to page 3' }));
    await waitFor(() => {
      expect(mockUserGamesList).toHaveBeenCalledWith('token', expect.objectContaining({
        page: 3,
        q: 'Alpha',
      }));
    });
  });

  it('creates a deep report with the selected game adapter arguments', async () => {
    render(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Analysis report' })).toBeInTheDocument());

    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Generate Advanced report' }));
    await waitFor(() => expect(mockCreateReport).toHaveBeenCalledWith({
      userGameId: 'game-1', reportType: 'deep', totalMoves: 2,
    }));
  });

  it('removes a create failure alert when the shared hook recovers', async () => {
    mockCreateReport.mockRejectedValue(new Error('Create failed'));
    const { rerender } = render(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Analysis report' })).toBeInTheDocument());

    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Generate Normal report' }));
    await waitFor(() => expect(mockCreateReport).toHaveBeenCalled());

    reportTasksFixture = { ...reportTasksFixture, error: 'Create failed' };
    rerender(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    expect(screen.getByText('Create failed')).toBeInTheDocument();

    reportTasksFixture = { ...reportTasksFixture, error: null };
    rerender(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    expect(screen.queryByText('Create failed')).not.toBeInTheDocument();
  });

  it('shows an optimistic queued report until creation reconciles with the server task', async () => {
    const { rerender } = render(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Analysis report' })).toBeInTheDocument());
    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Generate Normal report' }));

    expect(mockCreateReport).toHaveBeenCalledWith({
      userGameId: 'game-1', reportType: 'normal', totalMoves: 2,
    });
    setReportTasks([{
      id: -1, user_game_id: 'game-1', status: 'pending', report_type: 'normal',
      total_moves: 2, analyzed_moves: 0, requested_visits: 500,
    }]);
    rerender(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    expect(screen.getByText('Normal report Queued')).toBeInTheDocument();
    expect(document.querySelector('.report-card-progress')).toBeNull();

    setReportTasks([{
      id: 41, user_game_id: 'game-1', status: 'running', report_type: 'normal',
      total_moves: 2, analyzed_moves: 1, requested_visits: 500,
    }]);
    rerender(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    expect(screen.getByText('Normal report Analyzing 1/2')).toBeVisible();
  });

  it('surfaces a delete rejection and keeps the game visible', async () => {
    mockUserGamesDelete.mockRejectedValue(new Error('Delete denied'));
    render(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Delete game' })).toBeInTheDocument());

    fireEvent.click(screen.getByRole('button', { name: 'Delete game' }));
    fireEvent.click(screen.getByRole('button', { name: 'Delete game' }));

    expect(await screen.findByText('Delete denied')).toBeInTheDocument();
    expect(screen.getAllByText('Report Game').length).toBeGreaterThan(0);
  });

  it('dismisses shared hook errors through the supported hook boundary', async () => {
    reportTasksFixture = { ...reportTasksFixture, error: 'Task service unavailable' };
    render(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);

    expect(await screen.findByText('Task service unavailable')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Close' }));

    expect(mockClearTaskError).toHaveBeenCalledTimes(1);
  });

  it('removes a retry failure alert when the shared hook recovers', async () => {
    setReportTasks([{
      id: 15, user_game_id: 'game-1', status: 'failed', report_type: 'normal',
      total_moves: 2, analyzed_moves: 1, requested_visits: 500,
    }]);
    mockRetryReport.mockRejectedValue(new Error('Retry failed'));
    const { rerender } = render(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    await waitFor(() => expect(screen.getByRole('button', { name: 'Analysis report' })).toBeEnabled());

    fireEvent.click(screen.getByRole('button', { name: 'Analysis report' }));
    fireEvent.click(screen.getByRole('menuitem', { name: 'Retry Normal report' }));
    await waitFor(() => expect(mockRetryReport).toHaveBeenCalledWith(15));

    reportTasksFixture = { ...reportTasksFixture, error: 'Retry failed' };
    rerender(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    expect(screen.getByText('Retry failed')).toBeInTheDocument();

    reportTasksFixture = { ...reportTasksFixture, error: null };
    rerender(<MemoryRouter><GameNavigationProvider><ReportsPage /></GameNavigationProvider></MemoryRouter>);
    expect(screen.queryByText('Retry failed')).not.toBeInTheDocument();
  });
});

/* ── 未登录支 ──────────────────────────────────────────────────
 * 已登录支的**版式结论**（右栏三段和、没预览时动作区高 0、分页滚得到）全部由
 * `superpowers/tracks/galaxy-ui-redesign/loadbearing_reports_list.js` 在真浏览器里量，
 * 那是更强的证据，这里不重复写一遍弱的。留在 jsdom 里只守这一支：CI 里没人会去点它，
 * 而它上面有本次账本唯一那条「新增 1 类」——登录键。
 *
 * 变异实跑：① 未登录支改回迁移前那块光秃秃的 `<Alert>` → 两条都红；
 *           ② 去掉 `showBack={false}` → 「不画返回键」那条红。还原后各自变绿。
 */
describe('ReportsPage · 未登录支', () => {
  beforeEach(() => {
    setAuth(false);
  });

  it('走的是统一的棋盘页外壳，动作区里有登录键', () => {
    render(
      <MemoryRouter>
        {/* 这一支多包一层 `SettingsProvider`：未登录支会渲染 `LoginModal`，
            而它读 `useSettings`。已登录支不渲染它，所以上面 18 条一行没动。 */}
        <SettingsProvider>
          <GameNavigationProvider>
            <ReportsPage />
          </GameNavigationProvider>
        </SettingsProvider>
      </MemoryRouter>,
    );
    expect(screen.getByTestId('board-page-shell')).toBeInTheDocument();
    /* 断言落在**这个控件**上，不落在「动作区里有没有 button」上 ——
       动作区里可能还挂着别的东西，按容器断言会假绿（直播页那次的教训）。 */
    const login = screen.getByTestId('reports-login');
    expect(screen.getByTestId('board-rail-actions')).toContainElement(login);
  });

  it('复盘是一级导航页 —— 模块牌不画返回键', () => {
    render(
      <MemoryRouter>
        {/* 这一支多包一层 `SettingsProvider`：未登录支会渲染 `LoginModal`，
            而它读 `useSettings`。已登录支不渲染它，所以上面 18 条一行没动。 */}
        <SettingsProvider>
          <GameNavigationProvider>
            <ReportsPage />
          </GameNavigationProvider>
        </SettingsProvider>
      </MemoryRouter>,
    );
    const plate = screen.getByTestId('module-plate');
    expect(plate.querySelector('button[aria-label^="返回"], button[aria-label^="Back"]')).toBeNull();
  });
});
