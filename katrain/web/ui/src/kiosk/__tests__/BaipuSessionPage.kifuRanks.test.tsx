import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useNavigate } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { cacheKifuMeta, getCachedKifuMeta, type BaipuKifuMeta, type BaipuStep } from '../../api/baipuApi';
import { kioskActivityStorage } from '../storage/kioskActivityStorage';
import BaipuSessionPage from '../pages/BaipuSessionPage';

const mocks = vi.hoisted(() => ({
  auth: { user: { uuid: 'u1' } as { uuid: string } | null, identityKey: 'u1' as string | null, isGuest: false, isLoading: false },
  lang: 'cn',
  baipuLoad: vi.fn(),
  getAlbum: vi.fn(),
  historyOpen: vi.fn(),
  historySave: vi.fn(),
  historyResolve: vi.fn(),
  historyState: {} as Record<string, unknown>,
  tCn: (key: string, fallback?: string) => {
    void key;
    return fallback ?? '';
  },
  tEn: (key: string, fallback?: string) => {
    if (key === 'strength:dan') return ' dan';
    if (key === 'strength:professional_dan_format') return '{rank}p';
    if (key === 'strength:kyu') return ' kyu';
    if (key === 'strength:amateur') return ' amateur';
    return fallback ?? '';
  },
}));

vi.mock('../../context/AuthContext', () => ({ useAuth: () => mocks.auth }));
vi.mock('../../hooks/useTranslation', () => ({
  useTranslation: () => ({ t: mocks.lang === 'en' ? mocks.tEn : mocks.tCn, lang: mocks.lang }),
}));
vi.mock('../hooks/useBaipuSessionHistory', () => ({
  useBaipuSessionHistory: () => ({
    sgf: '(;SZ[19]PB[於之莹]PW[仲邑堇];B[pd];W[dp])',
    name: '吴清源杯',
    loading: false,
    error: null,
    record: null,
    saving: false,
    saveError: null,
    historyId: null,
    ...mocks.historyState,
    open: mocks.historyOpen,
    save: mocks.historySave,
    resolve: mocks.historyResolve,
  }),
}));
vi.mock('../../api/baipuApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/baipuApi')>();
  return { ...actual, BaipuAPI: { ...actual.BaipuAPI, load: mocks.baipuLoad } };
});
vi.mock('../../api/kifuApi', () => ({ KifuAPI: { getAlbum: mocks.getAlbum } }));
vi.mock('../../api/ledApi', () => ({
  LedAPI: {
    point: vi.fn(async () => ({ connected: false })),
    points: vi.fn(async () => ({ connected: false })),
    clear: vi.fn(async () => ({ connected: false })),
  },
}));
vi.mock('../context/VisionContext', () => ({ useOptionalVision: () => null }));
vi.mock('../../hooks/useSound', () => ({ useSound: () => ({ play: vi.fn() }) }));
vi.mock('../hooks/useVisionSync', () => ({
  useVisionSync: () => ({ syncEvents: [], latestEvent: null, setupProgress: null, isSetupComplete: false, connected: false }),
}));
vi.mock('../hooks/usePhysicalBaipu', () => ({ usePhysicalBaipu: () => ({}) }));

const STEPS: BaipuStep[] = [
  { kind: 'move', move_index: 0, property: 'B', row: 3, col: 15, color: 'B', removed: [], board_hash: 'h0' },
];

const renderAt = (entry: string | { pathname: string; state?: Record<string, unknown> }) =>
  render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/kiosk/baipu/session/:source" element={<BaipuSessionPage collect={false} />} />
      </Routes>
    </MemoryRouter>,
  );

describe('BaipuSessionPage Kifu rank resolution & fallback', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.getAlbum.mockReset();
    localStorage.clear();
    mocks.lang = 'cn';
    Object.assign(mocks.auth, { user: { uuid: 'u1' }, identityKey: 'u1', isGuest: false, isLoading: false });
    mocks.historyState = {};
    mocks.baipuLoad.mockReset();
    mocks.baipuLoad.mockResolvedValue({
      board_size: 19,
      steps: STEPS,
      meta: { player_black: '於之莹', player_white: '仲邑堇', handicap: 0, komi: 7.5 },
    });
    mocks.getAlbum.mockResolvedValue({
      id: 179408,
      display_player_black: '於之莹',
      display_player_white: '仲邑堇',
      display_black_rank: '8p',
      display_white_rank: '4p',
      black_rank: null,
      white_rank: null,
    });
  });

  it('displays router-state kifuMeta immediately while live fetch is pending and writes through on live resolution', async () => {
    let finishGetAlbum!: (v: Record<string, unknown>) => void;
    mocks.getAlbum.mockImplementationOnce(() => new Promise((resolve) => { finishGetAlbum = resolve; }));
    const navMeta: BaipuKifuMeta = {
      album_id: 179408,
      display_black_rank: '7p',
      display_white_rank: '3p',
    };
    renderAt({ pathname: '/kiosk/baipu/session/kifu_179408', state: { kifuMeta: navMeta } });

    expect(await screen.findByText('七段')).toHaveClass('kiosk-player-rank');
    expect(screen.getByText('三段')).toHaveClass('kiosk-player-rank');
    expect(screen.queryByText('等级未知')).toBeNull();

    await act(async () => {
      finishGetAlbum({
        id: 179408,
        display_player_black: '於之莹',
        display_player_white: '仲邑堇',
        display_black_rank: '8p',
        display_white_rank: '4p',
        black_rank: null,
        white_rank: null,
      });
    });

    expect(await screen.findByText('八段')).toHaveClass('kiosk-player-rank');
    expect(screen.getByText('四段')).toHaveClass('kiosk-player-rank');
    expect(getCachedKifuMeta('kifu_179408', kioskActivityStorage('u1', false))?.display_black_rank).toBe('8p');
  });

  it('waits for auth hydration then fetches live ranks on direct URL reload without router state', async () => {
    mocks.auth.isLoading = true;
    const view = renderAt('/kiosk/baipu/session/kifu_179408');
    await screen.findByTestId('baipu-pcard');
    expect(mocks.getAlbum).not.toHaveBeenCalled();

    mocks.auth.isLoading = false;
    view.rerender(
      <MemoryRouter initialEntries={['/kiosk/baipu/session/kifu_179408']}>
        <Routes>
          <Route path="/kiosk/baipu/session/:source" element={<BaipuSessionPage collect={false} />} />
        </Routes>
      </MemoryRouter>,
    );

    await waitFor(() => expect(mocks.getAlbum).toHaveBeenCalledWith(179408, 'cn', expect.any(AbortSignal)));
    expect(await screen.findByText('八段')).toHaveClass('kiosk-player-rank');
    expect(screen.getByText('四段')).toHaveClass('kiosk-player-rank');
  });

  it('falls back silently to cached kifuMeta or SGF ranks when KifuAPI.getAlbum fails offline', async () => {
    mocks.getAlbum.mockRejectedValueOnce(new Error('offline'));
    cacheKifuMeta(
      'kifu_179408',
      { album_id: 179408, display_black_rank: '8p', display_white_rank: null, white_rank: null },
      kioskActivityStorage('u1', false),
    );
    mocks.baipuLoad.mockResolvedValueOnce({
      board_size: 19,
      steps: STEPS,
      meta: { player_black: '於之莹', player_white: '仲邑堇', player_white_rank: '4p' },
    });

    renderAt('/kiosk/baipu/session/kifu_179408');
    expect(await screen.findByText('八段')).toHaveClass('kiosk-player-rank');
    expect(screen.getByText('四段')).toHaveClass('kiosk-player-rank');
    expect(screen.queryByText('等级未知')).toBeNull();
  });

  it('omits .kiosk-player-rank completely when Kifu rank is unavailable or explicitly suppressed with empty string', async () => {
    mocks.getAlbum.mockResolvedValueOnce({
      id: 179408,
      display_player_black: '吴清源',
      display_player_white: '木谷实',
      display_black_rank: '',
      black_rank: '前人',
      display_white_rank: null,
      white_rank: null,
    });
    mocks.baipuLoad.mockResolvedValueOnce({
      board_size: 19,
      steps: STEPS,
      meta: { player_black: '吴清源', player_white: '木谷实', player_black_rank: '前人' },
    });

    renderAt('/kiosk/baipu/session/kifu_179408');
    await waitFor(() => expect(mocks.getAlbum).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('吴清源')).toBeInTheDocument();
    await waitFor(() => expect(document.querySelectorAll('.kiosk-player-rank')).toHaveLength(0));
    expect(screen.queryByText('等级未知')).toBeNull();
  });

  it('re-fetches on language change and ignores stale responses after language or source changes', async () => {
    let finishCn!: (v: Record<string, unknown>) => void;
    let finishEn!: (v: Record<string, unknown>) => void;
    mocks.getAlbum
      .mockImplementationOnce((_id, _lang, signal) => new Promise((resolve) => {
        finishCn = (val) => resolve(val);
        void signal;
      }))
      .mockImplementationOnce(() => new Promise((resolve) => {
        finishEn = (val) => resolve(val);
      }));

    const view = renderAt('/kiosk/baipu/session/kifu_179408');
    await waitFor(() => expect(mocks.getAlbum).toHaveBeenCalledWith(179408, 'cn', expect.any(AbortSignal)));

    mocks.lang = 'en';
    view.rerender(
      <MemoryRouter initialEntries={['/kiosk/baipu/session/kifu_179408']}>
        <Routes>
          <Route path="/kiosk/baipu/session/:source" element={<BaipuSessionPage collect={false} />} />
        </Routes>
      </MemoryRouter>,
    );
    await waitFor(() => expect(mocks.getAlbum).toHaveBeenCalledWith(179408, 'en', expect.any(AbortSignal)));

    // Stale 'cn' promise resolves AFTER switching to 'en' (even if mock ignored AbortSignal):
    await act(async () => {
      finishCn({
        id: 179408,
        display_player_black: 'Stale CN Black',
        display_player_white: 'Stale CN White',
        display_black_rank: '6p',
        display_white_rank: '2p',
      });
    });
    expect(screen.queryByText('Stale CN Black')).toBeNull();

    await act(async () => {
      finishEn({
        id: 179408,
        display_player_black: 'Yu Zhiying',
        display_player_white: 'Sumire Nakamura',
        display_black_rank: '8p',
        display_white_rank: '4p',
      });
    });
    expect(await screen.findByText('Yu Zhiying')).toBeInTheDocument();
    expect(screen.getByText('8p')).toHaveClass('kiosk-player-rank');
    expect(screen.getByText('4p')).toHaveClass('kiosk-player-rank');
  });

  it('ignores non-positive kifu_0 and preserves legacy unknown-rank badge for non-kifu sessions', async () => {
    renderAt('/kiosk/baipu/session/kifu_0');
    expect(await screen.findAllByText('等级未知')).toHaveLength(2);
    expect(mocks.getAlbum).not.toHaveBeenCalled();
  });

  it('does not leak stale localized display names across offline language switch and clears live ranks on route transitions', async () => {
    function Harness() {
      const navigate = useNavigate();
      return (
        <>
          <button type="button" data-testid="go-179407" onClick={() => navigate('/kiosk/baipu/session/kifu_179407')} />
          <button type="button" data-testid="go-g1" onClick={() => navigate('/kiosk/baipu/session/g1')} />
          <Routes>
            <Route path="/kiosk/baipu/session/:source" element={<BaipuSessionPage collect={false} />} />
          </Routes>
        </>
      );
    }

    mocks.lang = 'en';
    mocks.getAlbum.mockRejectedValueOnce(new Error('offline'));
    cacheKifuMeta(
      'kifu_179408',
      {
        album_id: 179408,
        lang: 'cn',
        display_player_black: '中文旧名',
        player_black: 'Yu Zhiying',
        display_black_rank: '8p',
        display_white_rank: '4p',
      },
      kioskActivityStorage('u1', false),
    );
    render(
      <MemoryRouter initialEntries={['/kiosk/baipu/session/kifu_179408']}>
        <Harness />
      </MemoryRouter>,
    );
    expect(await screen.findByText('Yu Zhiying')).toBeInTheDocument();
    expect(screen.queryByText('中文旧名')).toBeNull();
    expect(screen.getByText('8p')).toHaveClass('kiosk-player-rank');

    mocks.lang = 'cn';
    mocks.getAlbum.mockResolvedValueOnce({
      id: 179407,
      display_player_black: '金恩持',
      display_player_white: '周泓余',
      display_black_rank: '9p',
      display_white_rank: '7p',
      black_rank: null,
      white_rank: null,
    });
    fireEvent.click(screen.getByTestId('go-179407'));
    expect(await screen.findByText('金恩持')).toBeInTheDocument();
    expect(screen.getByText('九段')).toHaveClass('kiosk-player-rank');
    expect(screen.getByText('七段')).toHaveClass('kiosk-player-rank');
    expect(screen.queryByText('8p')).toBeNull();

    fireEvent.click(screen.getByTestId('go-g1'));
    expect(await screen.findAllByText('等级未知')).toHaveLength(2);
    expect(screen.queryByText('金恩持')).toBeNull();
  });
});
