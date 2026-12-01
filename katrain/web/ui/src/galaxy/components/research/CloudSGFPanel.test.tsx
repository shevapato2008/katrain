import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import GameLibraryModal from './CloudSGFPanel';
import { vi, describe, it, expect, Mock, beforeEach } from 'vitest';
import { useAuth } from '../../../context/AuthContext';

const { locale } = vi.hoisted(() => ({ locale: { current: 'cn' } }));
vi.mock('../../../hooks/useTranslation', () => ({
  useTranslation: () => ({
    lang: locale.current,
    t: (key: string, fallback?: string) => ({
      'result:black_win': { cn: '黑胜', en: 'B+' },
      'result:resign': { cn: '中盘', en: 'R' },
    } as Record<string, Record<string, string>>)[key]?.[locale.current] ?? fallback ?? key,
  }),
}));

// Mock fetch
global.fetch = vi.fn();

// Mock useAuth
vi.mock('../../../context/AuthContext', async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useAuth: vi.fn(),
  };
});

// Mock KifuAPI
vi.mock('../../../api/kifuApi', () => ({
  KifuAPI: {
    getAlbums: vi.fn(),
    getAlbum: vi.fn(),
  },
}));

// Mock UserGamesAPI
vi.mock('../../api/userGamesApi', () => ({
  UserGamesAPI: {
    list: vi.fn(),
    get: vi.fn(),
  },
}));

import { KifuAPI } from '../../../api/kifuApi';
import { UserGamesAPI } from '../../api/userGamesApi';

describe('GameLibraryModal', () => {
  const mockOnClose = vi.fn();
  const mockOnLoadGame = vi.fn();

  beforeEach(() => {
    vi.resetAllMocks();
    locale.current = 'cn';
    (useAuth as Mock).mockReturnValue({ token: 'mock-token', status: 'authenticated', isAuthenticated: true, isGuest: false, identityKey: 'one' });
  });

  it('renders when open', () => {
    (UserGamesAPI.list as Mock).mockResolvedValueOnce({
      items: [],
      total: 0,
      page: 1,
      page_size: 15,
    });

    render(<GameLibraryModal open={true} onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    expect(screen.getByText('棋谱库')).toBeInTheDocument();
  });

  it('shows category tabs', () => {
    (UserGamesAPI.list as Mock).mockResolvedValueOnce({
      items: [],
      total: 0,
      page: 1,
      page_size: 15,
    });

    render(<GameLibraryModal open={true} onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    expect(screen.getByText('我的棋谱')).toBeInTheDocument();
    expect(screen.getByText('我的盘面')).toBeInTheDocument();
    expect(screen.getByText('大赛棋谱')).toBeInTheDocument();
  });

  it('fetches personal games on open', async () => {
    const mockGames = {
      items: [
        {
          id: 'abc123',
          title: 'Test Game',
          player_black: 'Alice',
          player_white: 'Bob',
          result: 'B+R',
          move_count: 120,
          source: 'research',
          category: 'game',
          board_size: 19,
          rules: 'chinese',
          komi: 7.5,
          game_type: null,
          event: null,
          game_date: '2026-01-15',
          created_at: '2026-01-15T10:00:00',
          updated_at: null,
          user_id: 1,
        },
      ],
      total: 1,
      page: 1,
      page_size: 15,
    };
    (UserGamesAPI.list as Mock).mockResolvedValueOnce(mockGames);

    render(<GameLibraryModal open={true} onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);

    await waitFor(() => {
      expect(UserGamesAPI.list).toHaveBeenCalledWith('mock-token', expect.objectContaining({
        category: 'game',
        page: 1,
        page_size: 15,
      }));
    });

    await waitFor(() => {
      expect(screen.getByText('Test Game')).toBeInTheDocument();
    });
  });

  it('switches to public kifu category', async () => {
    (UserGamesAPI.list as Mock).mockResolvedValueOnce({
      items: [],
      total: 0,
      page: 1,
      page_size: 15,
    });
    (KifuAPI.getAlbums as Mock).mockResolvedValueOnce({
      items: [
        { id: 1, title: 'Tournament Game', player_black: 'Lee', player_white: 'Ke',
          display_event: 'Tournament Game', display_player_black: 'Lee', display_player_white: 'Ke',
          result: 'W+2.5', move_count: 250, sgf_content: '(;FF[4];B[pd])' },
      ],
      total: 1,
    });

    render(<GameLibraryModal open={true} onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);

    // Wait for initial load
    await waitFor(() => {
      expect(UserGamesAPI.list).toHaveBeenCalled();
    });

    // Click on public kifu tab
    fireEvent.click(screen.getByText('大赛棋谱'));

    await waitFor(() => {
      expect(KifuAPI.getAlbums).toHaveBeenCalled();
    });

    await waitFor(() => {
      expect(screen.getByText('Tournament Game')).toBeInTheDocument();
    });
  });

  it('formats a public kifu result in Chinese without changing the raw result', async () => {
    locale.current = 'cn';
    const album = { id: 1, display_event: 'Tournament', display_player_black: 'Lee',
      display_player_white: 'Ke', result: 'B+R', move_count: 100 };
    (UserGamesAPI.list as Mock).mockResolvedValueOnce({ items: [], total: 0 });
    (KifuAPI.getAlbums as Mock).mockResolvedValueOnce({ items: [album], total: 1 });
    render(<GameLibraryModal open onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    fireEvent.click(screen.getByText('大赛棋谱'));
    expect(await screen.findByText('黑胜中盘')).toBeInTheDocument();
    expect(KifuAPI.getAlbums).toHaveBeenCalledWith(expect.objectContaining({ lang: 'cn' }));
    expect(album.result).toBe('B+R');
    expect(screen.queryByText('B+R')).not.toBeInTheDocument();
  });

  it('loads a game and closes modal', async () => {
    (UserGamesAPI.list as Mock).mockResolvedValueOnce({
      items: [
        {
          id: 'abc123',
          title: 'My Game',
          player_black: 'A',
          player_white: 'B',
          result: '',
          move_count: 50,
          source: 'research',
          category: 'game',
          board_size: 19,
          rules: 'chinese',
          komi: 7.5,
          game_type: null,
          event: null,
          game_date: null,
          created_at: '2026-01-15T10:00:00',
          updated_at: null,
          user_id: 1,
        },
      ],
      total: 1,
      page: 1,
      page_size: 15,
    });
    (UserGamesAPI.get as Mock).mockResolvedValueOnce({
      id: 'abc123',
      sgf_content: '(;FF[4]SZ[19];B[pd];W[dp])',
    });

    render(<GameLibraryModal open={true} onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);

    await waitFor(() => {
      expect(screen.getByText('My Game')).toBeInTheDocument();
    });

    fireEvent.click(screen.getByText('My Game'));

    await waitFor(() => {
      expect(UserGamesAPI.get).toHaveBeenCalledWith('mock-token', 'abc123');
    });

    await waitFor(() => {
      expect(mockOnLoadGame).toHaveBeenCalledWith('(;FF[4]SZ[19];B[pd];W[dp])');
      expect(mockOnClose).toHaveBeenCalled();
    });
  });

  it('shows login prompt when not authenticated', () => {
    (useAuth as Mock).mockReturnValue({ token: null, status: 'guest', isAuthenticated: false, isGuest: false, identityKey: null });

    render(<GameLibraryModal open={true} onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);

    expect(screen.getByRole('button', { name: '登录并继续' })).toBeInTheDocument();
  });

  it('does not render when closed', () => {
    const { container } = render(<GameLibraryModal open={false} onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    expect(container.querySelector('[role="dialog"]')).toBeNull();
  });
  it.each(['checking', 'unavailable'])('does not request personal groups with a retained token during %s', (status) => {
    (useAuth as Mock).mockReturnValue({ token: 'saved-token', status, isAuthenticated: false, isGuest: false, identityKey: null, retry: vi.fn() });
    render(<GameLibraryModal open onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    expect(UserGamesAPI.list).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog', { name: status === 'checking' ? '正在确认登录状态' : '暂时无法确认登录状态' })).toBeInTheDocument();
  });
  it('ignores old personal records after changing identity', async () => {
    let finish: (value: unknown) => void = () => {};
    (UserGamesAPI.list as Mock).mockImplementationOnce(() => new Promise((resolve) => { finish = resolve; }));
    const view = render(<GameLibraryModal open onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    (useAuth as Mock).mockReturnValue({ token: 'new-token', status: 'authenticated', isAuthenticated: true, identityKey: 'two' });
    (UserGamesAPI.list as Mock).mockResolvedValueOnce({ items: [], total: 0 });
    view.rerender(<GameLibraryModal open onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    await act(async () => { finish({ items: [{ id: 'old', title: 'OLD PRIVATE GAME' }], total: 1 }); });
    expect(screen.queryByText('OLD PRIVATE GAME')).not.toBeInTheDocument();
  });
  it('lets anonymous readers cancel to the public tournament library', async () => {
    (useAuth as Mock).mockReturnValue({ token: null, status: 'guest', isAuthenticated: false, identityKey: null });
    (KifuAPI.getAlbums as Mock).mockResolvedValueOnce({ items: [{ id: 1, title: 'PUBLIC GAME' }], total: 1 });
    render(<GameLibraryModal open onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    fireEvent.click(screen.getByRole('button', { name: '继续浏览' }));
    expect(await screen.findByText('PUBLIC GAME')).toBeInTheDocument();
    expect(UserGamesAPI.list).not.toHaveBeenCalled();
  });

  it.each([
    { source: 'play_ai', display: '公开棋手', expected: '公开棋手' },
    { source: 'import', display: undefined, expected: 'u_0123456789abcdefabcd' },
  ])('uses trusted display names for $source library titles and preserves external names', async ({ source, display, expected }) => {
    const internal = 'u_0123456789abcdefabcd';
    (UserGamesAPI.list as Mock).mockResolvedValueOnce({ items: [{
      id: 'account-game', source, title: null, player_black: internal, player_white: '外部白方',
      display_player_black: display, move_count: 1,
    }], total: 1 });
    render(<GameLibraryModal open onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    expect(await screen.findByText(`${expected} vs 外部白方`)).toBeInTheDocument();
    if (display) expect(document.body).not.toHaveTextContent(internal);
  });

  it('passes display_player names when selecting a personal OGS game or public kifu', async () => {
    const internal = 'u_f26119dcf289dbfd5617';
    (UserGamesAPI.list as Mock).mockResolvedValueOnce({
      items: [{
        id: 'ogs-1', title: 'OGS vs Rival',
        player_black: internal, player_white: 'OGS_Rival',
        display_player_black: 'shuang', display_player_white: 'OGS_Rival',
        result: 'B+R', move_count: 100, source: 'play_human', platform: 'ogs', game_type: 'pvp_online', category: 'game',
      }],
      total: 1, page: 1, page_size: 15,
    });
    (UserGamesAPI.get as Mock).mockResolvedValueOnce({
      id: 'ogs-1',
      sgf_content: `(;FF[4]GM[1]SZ[19]PB[${internal}]PW[OGS_Rival];B[pd];W[dp])`,
      display_player_black: 'shuang',
      display_player_white: 'OGS_Rival',
    });

    render(<GameLibraryModal open={true} onClose={mockOnClose} onLoadGame={mockOnLoadGame} />);
    fireEvent.click(await screen.findByText('OGS vs Rival'));
    await waitFor(() => {
      expect(mockOnLoadGame).toHaveBeenCalledWith(
        `(;FF[4]GM[1]SZ[19]PB[${internal}]PW[OGS_Rival];B[pd];W[dp])`,
        { display_player_black: 'shuang', display_player_white: 'OGS_Rival' },
      );
    });

    (KifuAPI.getAlbums as Mock).mockResolvedValueOnce({
      items: [{ id: 1, display_event: 'Tournament', display_player_black: 'Lee', display_player_white: 'Ke', result: 'B+R', move_count: 100 }],
      total: 1,
    });
    (KifuAPI.getAlbum as Mock).mockResolvedValueOnce({
      id: 1,
      sgf_content: '(;FF[4]GM[1]SZ[19]PB[BlackRaw]PW[WhiteRaw];B[pd])',
      display_player_black: 'Lee',
      display_player_white: 'Ke',
    });
    fireEvent.click(screen.getByText('大赛棋谱'));
    fireEvent.click(await screen.findByText('Tournament'));
    await waitFor(() => {
      expect(KifuAPI.getAlbum).toHaveBeenCalledWith(1, 'cn');
      expect(mockOnLoadGame).toHaveBeenCalledWith(
        '(;FF[4]GM[1]SZ[19]PB[BlackRaw]PW[WhiteRaw];B[pd])',
        { display_player_black: 'Lee', display_player_white: 'Ke' },
      );
    });
  });

});
