import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { ThemeProvider } from '@mui/material';
import { kioskTheme } from '../theme';

vi.mock('../../features/report/useReportTasks', () => ({
  useReportTasks: () => ({
    pendingQuote: null,
    quoteBusy: false,
    error: null,
    createReport: vi.fn().mockResolvedValue({ id: 99 }),
  }),
}));

vi.mock('../../api', () => ({
  API: {
    quickAnalyze: vi.fn().mockResolvedValue({ turnInfos: [{ moveInfos: [], ownership: null }] }),
    analysisScan: vi.fn().mockResolvedValue({}),
    analysisProgress: vi.fn(),
  },
}));

vi.mock('../../api/kifuApi', () => ({
  KifuAPI: {
    getAlbum: vi.fn(),
    getAlbums: vi.fn().mockResolvedValue({ items: [], total: 0, page: 1, page_size: 15 }),
  },
}));

const { loadFromSGF, boardPlayers, setPlayerBlack, setPlayerWhite, createGame } = vi.hoisted(() => {
  const players = { black: '', white: '' };
  return {
    boardPlayers: players,
    loadFromSGF: vi.fn().mockReturnValue({ success: true }),
    setPlayerBlack: vi.fn((name: string) => { players.black = name; }),
    setPlayerWhite: vi.fn((name: string) => { players.white = name; }),
    createGame: vi.fn().mockResolvedValue({ id: 'saved-research-1', move_count: 2 }),
  };
});
vi.mock('../hooks/useResearchBoard', () => ({
  useResearchBoard: () => ({
    loadFromSGF,
    moves: [],
    stoneColors: [],
    currentMove: 0,
    boardSize: 19,
    handicapCount: 0,
    rules: 'japanese',
    komi: 6.5,
    handicap: 0,
    get playerBlack() { return boardPlayers.black; },
    get playerWhite() { return boardPlayers.white; },
    showMoveNumbers: false,
    placeMode: 'alternate',
    editMode: null,
    lastLoadClamped: false,
    lastLoadedSize: null,
    serializeToSGF: () => ({ sgf: '(;GM[1]FF[4];B[pd];W[dd])' }),
    getSnapshot: () => ({}),
    restoreSnapshot: vi.fn(),
    handleIntersectionClick: vi.fn(),
    handlePass: vi.fn(),
    handleClear: vi.fn(),
    handleMoveChange: vi.fn(),
    setPlaceMode: vi.fn(),
    setEditMode: vi.fn(),
    setShowMoveNumbers: vi.fn(),
    setRules: vi.fn(),
    setKomi: vi.fn(),
    setHandicap: vi.fn(),
    setPlayerBlack,
    setPlayerWhite,
    openLocalSGF: vi.fn(),
    saveLocalSGF: vi.fn(),
    copyToClipboard: vi.fn(),
  }),
}));
vi.mock('../../hooks/useResearchSession', () => ({
  useResearchSession: () => ({
    createSession: vi.fn().mockResolvedValue('s2'),
    gameState: null,
    sessionId: null,
    onNavigate: vi.fn(),
    onMove: vi.fn(),
    onPass: vi.fn(),
    destroySession: vi.fn(),
    toggleHints: vi.fn(),
    toggleOwnership: vi.fn(),
  }),
}));
const { auth } = vi.hoisted(() => ({
  auth: {
    current: {
      token: 'tok' as string | null,
      isAuthenticated: true,
      status: 'authenticated' as 'authenticated' | 'anonymous' | 'loading' | undefined,
      identityKey: 'user:1' as string | undefined,
      user: undefined as { id: number; username: string; public_username?: string | null } | null | undefined,
    },
  },
}));
vi.mock('../../context/AuthContext', () => ({ useAuth: () => auth.current }));
const { get } = vi.hoisted(() => ({
  get: vi.fn().mockResolvedValue({ id: 'g1', sgf_content: '(;GM[1]FF[4])' }),
}));
vi.mock('../../api/userGamesApi', () => ({ UserGamesAPI: { get, create: createGame, list: vi.fn() } }));

import ResearchPage from './ResearchPage';
import { getCurrentKioskActivityStorage, __resetKioskActivityStorageForTests } from '../storage/kioskActivityStorage';

beforeEach(() => {
  vi.clearAllMocks();
  boardPlayers.black = '';
  boardPlayers.white = '';
  sessionStorage.clear();
  auth.current = { token: 'tok', isAuthenticated: true, status: 'authenticated', identityKey: 'user:1', user: undefined };
  localStorage.clear();
  __resetKioskActivityStorageForTests();
});

const renderAt = (path: string) =>
  render(<ThemeProvider theme={kioskTheme}><MemoryRouter initialEntries={[path]}><ResearchPage /></MemoryRouter></ThemeProvider>);

describe('ResearchPage local-play review entry', () => {
  it('loads SGF handed off via the identity-scoped storage (复盘本局)', async () => {
    // Box-SSO guest mode (client-side zero-persistence, 4th layer): the handoff is routed
    // through the identity-scoped singleton, not raw sessionStorage directly.
    getCurrentKioskActivityStorage().setItem('kioskReviewSgf', '(;GM[1]FF[4])');
    renderAt('/kiosk/research');
    await waitFor(() => expect(loadFromSGF).toHaveBeenCalledWith('(;GM[1]FF[4])'));
    expect(getCurrentKioskActivityStorage().getItem('kioskReviewSgf')).toBeNull();
  });

  it('loads a recorded game by ?user_game_id', async () => {
    renderAt('/kiosk/research?user_game_id=g1');
    await waitFor(() => expect(get).toHaveBeenCalledWith('tok', 'g1'));
    await waitFor(() => expect(loadFromSGF).toHaveBeenCalledWith('(;GM[1]FF[4])'));
  });

  /**
   * S1 回归钉子(2026-09-14 调研):盒上严格 SSO 的 token 恒为 null,人是登录的
   * (凭据在 HttpOnly cookie 里)。闸判在 token 上时,屏 20「去研究」在盒上打开的是一块空盘。
   * 变异验证:把 ResearchPage 里的 `!isAuthenticated` 改回 `!token`,这条红。
   */
  it('token 为 null 而已登录(盒上):照样按 ?user_game_id 取谱', async () => {
    auth.current = { token: null, isAuthenticated: true };
    renderAt('/kiosk/research?user_game_id=g1&from=report');
    await waitFor(() => expect(get).toHaveBeenCalledWith(null, 'g1'));
    await waitFor(() => expect(loadFromSGF).toHaveBeenCalledWith('(;GM[1]FF[4])'));
  });

  it('没登录时不去取谱', async () => {
    auth.current = { token: null, isAuthenticated: false };
    renderAt('/kiosk/research?user_game_id=g1&from=report');
    await act(async () => { await Promise.resolve(); });
    expect(get).not.toHaveBeenCalled();
  });

  it('谱取不到时副标题说出来,不留一块没有解释的空盘', async () => {
    get.mockRejectedValueOnce(Object.assign(new Error('Request failed 503: {}'), { status: 503 }));
    renderAt('/kiosk/research?user_game_id=g1&from=report');
    expect(await screen.findByText('这一局读不到')).toBeInTheDocument();
  });

  // F6 回归钉子:谱是空字符串时以前直接 `return`,留一块没有副标题的空盘,
  // 和「还没开始摆」长得一模一样。
  it('谱是空字符串时也说读不到,不留一块没有解释的空盘', async () => {
    get.mockResolvedValueOnce({ id: 'g1', sgf_content: '' });
    renderAt('/kiosk/research?user_game_id=g1&from=report');
    expect(await screen.findByText('这一局读不到')).toBeInTheDocument();
    expect(loadFromSGF).not.toHaveBeenCalled();
  });

  // F6 回归钉子:`loadFromSGF` 的结果以前不检查(kifu 那条深链紧挨着的分支已经在查 `r.success`),
  // 谱解析失败时照样说「我的对局」,盘却是空的。
  it('loadFromSGF 解析失败时说读不到,不说「我的对局」', async () => {
    loadFromSGF.mockReturnValueOnce({ success: false, error: 'bad sgf' });
    renderAt('/kiosk/research?user_game_id=g1&from=report');
    expect(await screen.findByText('这一局读不到')).toBeInTheDocument();
    expect(screen.queryByText(/我的对局/)).toBeNull();
  });

  /**
   * 盒上以前 provenance 永远是 null,返回键落在组件里算好的 `backPath`(带 `task` ⇒ 这一份报告)。
   * S1 修通之后 provenance 有了,它若还写 `BACK` 表里的 `backTo.path`(报告**列表**),
   * 盒上「去研究 → 返回」就从回到这份报告退成回到列表 —— 屏 20 的单测注释明写 `task` 是为了回到这一份。
   */
  it('从报告进来,返回键回的是这一份报告,不是报告列表', async () => {
    auth.current = { token: null, isAuthenticated: true };
    render(
      <ThemeProvider theme={kioskTheme}>
        <MemoryRouter initialEntries={['/kiosk/research?user_game_id=g1&from=report&task=42']}>
          <Routes>
            <Route path="/kiosk/research" element={<ResearchPage />} />
            <Route path="/kiosk/report" element={<div>复盘屏</div>} />
            <Route path="/kiosk/report/:taskId" element={<div>报告屏</div>} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );
    const bar = screen.getByTestId('research-pagebar');
    await waitFor(() => expect(bar.querySelector('.kiosk-pagebar__sub')).toHaveTextContent('我的对局'));
    fireEvent.click(within(bar).getByRole('button', { name: /复盘/ }));
    expect(await screen.findByText('报告屏')).toBeInTheDocument();
  });

  // F8 回归钉子:`?task=` 被原样拼进 `/kiosk/report/${task}`,`?task=../../play` 能把
  // 「返回」带去任意路由。只收数字 id,认不出来就退回常量表里的报告列表。
  it('?task= 带路径参数时不原样拼进路由,退回复盘列表', async () => {
    auth.current = { token: null, isAuthenticated: true };
    render(
      <ThemeProvider theme={kioskTheme}>
        <MemoryRouter initialEntries={['/kiosk/research?user_game_id=g1&from=report&task=..%2F..%2Fplay']}>
          <Routes>
            <Route path="/kiosk/research" element={<ResearchPage />} />
            <Route path="/kiosk/report" element={<div>复盘屏</div>} />
            <Route path="/kiosk/report/:taskId" element={<div>报告屏</div>} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );
    const bar = screen.getByTestId('research-pagebar');
    await waitFor(() => expect(bar.querySelector('.kiosk-pagebar__sub')).toHaveTextContent('我的对局'));
    fireEvent.click(within(bar).getByRole('button', { name: /复盘/ }));
    expect(await screen.findByText('复盘屏')).toBeInTheDocument();
  });
  it.each([
    { source: 'play_ai', display: '公开棋手', expected: '公开棋手' },
    { source: 'import', display: undefined, expected: 'u_0123456789abcdefabcd' },
  ])('uses trusted display names in $source provenance and preserves external names', async ({ source, display, expected }) => {
    const internal = 'u_0123456789abcdefabcd';
    get.mockResolvedValueOnce({ id: 'g1', source, title: null, sgf_content: '(;GM[1]FF[4])',
      player_black: internal, player_white: '外部白方', display_player_black: display });
    renderAt('/kiosk/research?user_game_id=g1&from=report');
    await waitFor(() => expect(screen.getByTestId('research-pagebar')).toHaveTextContent(`${expected} vs 外部白方`));
    if (display) expect(document.body).not.toHaveTextContent(internal);
    expect(loadFromSGF).toHaveBeenCalledWith('(;GM[1]FF[4])');
  });

  it('hydrates display_player names after loading OGS SGF so saving research never leaks u_... handles', async () => {
    const internal = 'u_f26119dcf289dbfd5617';
    loadFromSGF.mockImplementationOnce(() => {
      boardPlayers.black = internal;
      boardPlayers.white = 'OGS_Rival';
      return { success: true };
    });
    get.mockResolvedValueOnce({
      id: 'ogs-g1',
      source: 'play_human',
      platform: 'ogs',
      game_type: 'pvp_online',
      title: null,
      sgf_content: `(;GM[1]FF[4]PB[${internal}]PW[OGS_Rival];B[pd];W[dd])`,
      player_black: internal,
      player_white: 'OGS_Rival',
      display_player_black: 'shuang',
      display_player_white: 'OGS_Rival',
      user_color: 'B',
    });
    renderAt('/kiosk/research?user_game_id=ogs-g1&from=report');
    await waitFor(() => expect(screen.getByTestId('research-pagebar')).toHaveTextContent('shuang vs OGS_Rival'));
    expect(setPlayerBlack).toHaveBeenCalledWith('shuang');
    expect(setPlayerWhite).toHaveBeenCalledWith('OGS_Rival');

    await act(async () => {
      fireEvent.click(within(screen.getByTestId('research-actions')).getByRole('button', { name: /创建复盘报告/ }));
    });
    await waitFor(() => expect(createGame).toHaveBeenCalledTimes(1));
    const savedPayload = createGame.mock.calls[0][1];
    expect(savedPayload.player_black).toBe('shuang');
    expect(savedPayload.player_white).toBe('OGS_Rival');
    expect(savedPayload.player_black).not.toBe(internal);
  });

  it('sanitizes internal handles in kioskReviewSgf handoff for both claimed and unclaimed accounts', async () => {
    const internal = 'u_f26119dcf289dbfd5617';
    const sgf = `(;GM[1]FF[4]PB[${internal}]PW[KataGo];B[pd];W[dd])`;

    // Claimed account -> hydrates public_username
    auth.current = {
      token: 'tok',
      isAuthenticated: true,
      status: 'authenticated',
      identityKey: 'user:1',
      user: { id: 1, username: internal, public_username: 'shuang' },
    };
    loadFromSGF.mockImplementationOnce(() => {
      boardPlayers.black = internal;
      boardPlayers.white = 'KataGo';
      return { success: true };
    });
    getCurrentKioskActivityStorage().setItem('kioskReviewSgf', sgf);
    const claimedView = renderAt('/kiosk/research?from=game');
    await waitFor(() => expect(setPlayerBlack).toHaveBeenCalledWith('shuang'));

    await act(async () => {
      fireEvent.click(within(screen.getByTestId('research-actions')).getByRole('button', { name: /创建复盘报告/ }));
    });
    await waitFor(() => expect(createGame).toHaveBeenCalledTimes(1));
    expect(createGame.mock.calls[0][1].player_black).toBe('shuang');
    expect(createGame.mock.calls[0][1].player_black).not.toBe(internal);
    claimedView.unmount();

    // Unclaimed account -> clears raw u_... handle instead of leaking
    vi.clearAllMocks();
    boardPlayers.black = '';
    boardPlayers.white = '';
    auth.current = {
      token: 'tok',
      isAuthenticated: true,
      status: 'authenticated',
      identityKey: 'user:1',
      user: { id: 1, username: internal, public_username: null },
    };
    loadFromSGF.mockImplementationOnce(() => {
      boardPlayers.black = internal;
      boardPlayers.white = 'KataGo';
      return { success: true };
    });
    getCurrentKioskActivityStorage().setItem('kioskReviewSgf', sgf);
    renderAt('/kiosk/research?from=game');
    await waitFor(() => expect(setPlayerBlack).toHaveBeenCalledWith(''));

    await act(async () => {
      fireEvent.click(within(screen.getByTestId('research-actions')).getByRole('button', { name: /创建复盘报告/ }));
    });
    await waitFor(() => expect(createGame).toHaveBeenCalledTimes(1));
    expect(createGame.mock.calls[0][1].player_black).toBeUndefined();
  });

});
