import { render, screen, act, renderHook, waitFor, fireEvent } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { resolveApiUrl, apiFetch } from '../utils/apiBase';
import { websocketUrl } from '../utils/websocketUrl';
import { CompanionProvider, useCompanion } from './CompanionContext';
import { SettingsProvider } from '../context/SettingsContext';
import KioskApp, { CompanionSurfaceSync } from '../kiosk/KioskApp';
import { KioskTypographyProvider, useKioskTypography } from '../kiosk/typography/KioskTypographyContext';
import { TutorialReadAPI } from '../api/tutorialApi';
import OgsCourseVideoPage from '../kiosk/pages/OgsCourseVideoPage';
import Board from '../components/Board';
import { useVisionSync } from '../kiosk/hooks/useVisionSync';
import { useGameSession } from '../hooks/useGameSession';
import { API, type GameState } from '../api';
import PlayInputGuard from '../kiosk/components/vision/PlayInputGuard';
import CompanionShareModal from '../kiosk/components/game/CompanionShareModal';

let overrideSettingsReturn: Record<string, unknown> | null = null;

vi.mock('../context/SettingsContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../context/SettingsContext')>();
  return {
    ...actual,
    useSettings: () => (overrideSettingsReturn ?? actual.useSettings()),
  };
});

describe('Single-source companion frontend', () => {
  beforeEach(() => {
    overrideSettingsReturn = null;
    vi.restoreAllMocks();
    sessionStorage.clear();
    localStorage.clear();
    delete (window as { __SMARTBOX_API_BASE__?: unknown }).__SMARTBOX_API_BASE__;
    delete (window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__;
    delete document.documentElement.dataset.companionMode;
    delete document.documentElement.dataset.companionFont;
  });

  afterEach(() => {
    overrideSettingsReturn = null;
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    delete (window as { __SMARTBOX_API_BASE__?: unknown }).__SMARTBOX_API_BASE__;
    delete (window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__;
    delete document.documentElement.dataset.companionMode;
    delete document.documentElement.dataset.companionFont;
  });

  it('routes 7-inch box companion calls to :8095 and enforces same-origin /d/<id> whitelist', () => {
    (window as { __SMARTBOX_API_BASE__?: unknown }).__SMARTBOX_API_BASE__ = '/d/box-01';
    expect(resolveApiUrl('/api/state')).toBe('/d/box-01/api/state');
    (window as { __SMARTBOX_API_BASE__?: unknown }).__SMARTBOX_API_BASE__ = 'https://evil.example/steal';
    expect(resolveApiUrl('/api/state')).toBe('/api/state');
    delete (window as { __SMARTBOX_API_BASE__?: unknown }).__SMARTBOX_API_BASE__;

    vi.stubGlobal('location', {
      protocol: 'http:',
      hostname: '127.0.0.1',
      port: '8081',
      host: '127.0.0.1:8081',
      search: '',
      pathname: '/kiosk/play',
    });
    expect(resolveApiUrl('/api/companion/qr')).toBe('http://127.0.0.1:8095/api/companion/qr');
    expect(resolveApiUrl('/api/state')).toBe('/api/state');
    expect(websocketUrl('/ws/companion/events')).toBe('ws://127.0.0.1:8095/ws/companion/events');
  });

  it('mutes and pauses 7-inch video when CompanionProvider broadcasts remote_media_playing', async () => {
    vi.spyOn(TutorialReadAPI, 'getOgsCourse').mockResolvedValue({
      lessons: [{ id: 'L1', chapter_id: 'C1', title: '征子基础' }],
    } as never);
    vi.spyOn(TutorialReadAPI, 'getOgsVideoManifest').mockResolvedValue({
      schema_version: 1,
      release_id: 'r1',
      language: 'zh-cn',
      playlists: { L1: [1] },
      clips: [{
        id: 1,
        lesson_id: 'L1',
        title: '例题1',
        book: 'B1',
        page: 1,
        duration: 30,
        poster_url: '',
        profiles: {
          'kiosk-7-v1': { url: 'https://modelstella.com/a.mp4', width: 1024, height: 600 },
          'galaxy-4k-v1': { url: 'https://modelstella.com/a-4k.mp4', width: 3840, height: 2160 },
        },
      }],
    } as never);
    const mockPause = vi.spyOn(HTMLMediaElement.prototype, 'pause').mockImplementation(() => {});

    render(
      <MemoryRouter initialEntries={['/kiosk/tutorial/lesson/L1/videos']}>
        <SettingsProvider>
          <CompanionProvider initialMediaState={{ remote_media_playing: true, active_client_id: 'ipad-1', lesson_id: 'L1', title: '征子' }}>
            <Routes><Route path="/kiosk/tutorial/lesson/:lessonId/videos" element={<OgsCourseVideoPage />} /></Routes>
          </CompanionProvider>
        </SettingsProvider>
      </MemoryRouter>,
    );
    const video = await screen.findByTestId('ogs-lesson-video') as HTMLVideoElement;
    expect(await screen.findByText(/大屏观看中/)).toBeInTheDocument();
    expect(mockPause).toHaveBeenCalled();
    expect(video.muted).toBe(true);
    expect(video.src).toContain('https://modelstella.com/a.mp4');
  });

  it('prefers galaxy-4k-v1 video stream in companion mode', async () => {
    (window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__ = true;
    vi.spyOn(TutorialReadAPI, 'getOgsCourse').mockResolvedValue({
      lessons: [{ id: 'L1', chapter_id: 'C1', title: '征子基础' }],
    } as never);
    vi.spyOn(TutorialReadAPI, 'getOgsVideoManifest').mockResolvedValue({
      schema_version: 1,
      release_id: 'r1',
      language: 'zh-cn',
      playlists: { L1: [1] },
      clips: [{
        id: 1,
        lesson_id: 'L1',
        title: '例题1',
        book: 'B1',
        page: 1,
        duration: 30,
        poster_url: '',
        profiles: {
          'kiosk-7-v1': { url: 'https://modelstella.com/a.mp4', width: 1024, height: 600 },
          'galaxy-4k-v1': { url: 'https://modelstella.com/a-4k.mp4', width: 3840, height: 2160 },
        },
      }],
    } as never);
    vi.stubGlobal('WebSocket', class { close() {} send() {} });

    render(
      <MemoryRouter initialEntries={['/kiosk/tutorial/lesson/L1/videos?companion=1']}>
        <SettingsProvider>
          <CompanionProvider>
            <Routes><Route path="/kiosk/tutorial/lesson/:lessonId/videos" element={<OgsCourseVideoPage />} /></Routes>
          </CompanionProvider>
        </SettingsProvider>
      </MemoryRouter>,
    );
    const video = await screen.findByTestId('ogs-lesson-video') as HTMLVideoElement;
    expect(video.src).toContain('https://modelstella.com/a-4k.mp4');
  });

  it('scales canvas buffer by devicePixelRatio on ResizeObserver changes', () => {
    Object.defineProperty(window, 'devicePixelRatio', { value: 2, configurable: true });
    let observerCb: ResizeObserverCallback | null = null;
    vi.stubGlobal('ResizeObserver', class {
      constructor(cb: ResizeObserverCallback) { observerCb = cb; }
      observe() {}
      unobserve() {}
      disconnect() {}
    });

    const { container } = render(<Board boardSize={19} stones={[]} width={400} height={400} />);
    const canvas = container.querySelector('canvas')!;
    expect(canvas.width).toBe(800);
    expect(canvas.height).toBe(800);

    Object.defineProperty(window, 'devicePixelRatio', { value: 3, configurable: true });
    act(() => {
      observerCb?.([], {} as ResizeObserver);
    });
    expect(canvas.width).toBe(1200);
    expect(canvas.height).toBe(1200);
  });

  it('useVisionSync with manageBinding=false preserves /ws/vision subscription without calling visionBind or visionUnbind', async () => {
    const sockets: Array<{ onopen: (() => void) | null; onmessage: ((e: MessageEvent) => void) | null; close: ReturnType<typeof vi.fn> }> = [];
    vi.stubGlobal('WebSocket', class {
      onopen: (() => void) | null = null;
      onmessage: ((e: MessageEvent) => void) | null = null;
      onerror: ((e: Event) => void) | null = null;
      onclose: (() => void) | null = null;
      close = vi.fn();
      constructor(readonly url: string) { sockets.push(this); }
    });
    const bindSpy = vi.spyOn(API, 'visionBind').mockResolvedValue(undefined);
    const unbindSpy = vi.spyOn(API, 'visionUnbind').mockResolvedValue(undefined);

    const { result, unmount } = renderHook(() =>
      useVisionSync('session-1', undefined, 'game-1', true, { manageBinding: false }),
    );
    await waitFor(() => expect(sockets).toHaveLength(1));
    expect(bindSpy).not.toHaveBeenCalled();

    act(() => {
      sockets[0].onopen?.();
      sockets[0].onmessage?.({
        data: JSON.stringify({ type: 'move_detected', session_id: 'session-1', data: { col: 3, row: 3 } }),
      } as MessageEvent);
    });
    expect(result.current.connected).toBe(true);
    expect(result.current.latestEvent?.type).toBe('move_detected');

    unmount();
    expect(unbindSpy).not.toHaveBeenCalled();
  });

  it('useGameSession sends optimistic sync headers, refreshes on 409 seq_conflict, and suppresses local echo sounds', async () => {
    const sockets: Array<{
      onopen: (() => void) | null;
      onmessage: ((e: MessageEvent) => void) | null;
      onclose: ((e: { code: number; reason: string; wasClean: boolean }) => void) | null;
      close: ReturnType<typeof vi.fn>;
      send: ReturnType<typeof vi.fn>;
    }> = [];
    vi.stubGlobal('WebSocket', class {
      static OPEN = 1;
      readyState = 1;
      onopen: (() => void) | null = null;
      onmessage: ((e: MessageEvent) => void) | null = null;
      onclose: ((e: { code: number; reason: string; wasClean: boolean }) => void) | null = null;
      close = vi.fn();
      send = vi.fn();
      constructor() { sockets.push(this); }
    });

    const played: string[] = [];
    vi.stubGlobal('Audio', class {
      currentTime = 0;
      volume = 1;
      constructor(readonly src: string) {}
      play = vi.fn(() => { played.push(this.src); return Promise.resolve(); });
    });
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => { cb(0); return 1; });
    vi.stubGlobal('cancelAnimationFrame', () => {});

    const initialState = { game_id: 'g1', seq: 5, current_node_id: 10 } as GameState;
    const authoritativeState = { game_id: 'g1', seq: 6, current_node_id: 11, origin_client_id: 'other-client' } as GameState;

    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.startsWith('/api/state')) {
        return new Response(JSON.stringify({ session_id: 's1', state: initialState }), { status: 200 });
      }
      if (url === '/api/move') {
        return new Response(
          JSON.stringify({ detail: 'seq_conflict', current_game_id: 'g1', current_seq: 6, state: authoritativeState }),
          { status: 409, headers: { 'Content-Type': 'application/json' } },
        );
      }
      return new Response('{}', { status: 200 });
    });

    const { result } = renderHook(() => useGameSession({ token: 'tok', localClientId: 'local-ipad' }));
    act(() => result.current.setSessionId('s1'));
    await waitFor(() => expect(sockets).toHaveLength(1));

    await act(async () => {
      await result.current.onMove(3, 3);
    });

    const moveCall = fetchMock.mock.calls.find(([url]) => url === '/api/move');
    expect(moveCall).toBeTruthy();
    const headers = (moveCall![1]?.headers ?? {}) as Record<string, string>;
    expect(headers['X-Companion-Client-Id']).toBe('local-ipad');
    expect(headers['X-Expected-Game-Id']).toBe('g1');
    expect(headers['X-Expected-Seq']).toBe('5');
    expect(result.current.gameState?.seq).toBe(6);
    expect(result.current.gameState?.current_node_id).toBe(11);

    // Local echo sound should be suppressed when origin_client_id === localClientId
    act(() => {
      sockets[0].onmessage?.({
        data: JSON.stringify({
          type: 'game_update',
          state: { game_id: 'g1', seq: 7, current_node_id: 12, origin_client_id: 'local-ipad' },
        }),
      } as MessageEvent);
      sockets[0].onmessage?.({
        data: JSON.stringify({ type: 'sound', data: { sound: 'stone1', after_node_id: 12 } }),
      } as MessageEvent);
    });
    expect(played).toEqual([]);

    // Remote client move sound SHOULD play
    act(() => {
      sockets[0].onmessage?.({
        data: JSON.stringify({
          type: 'game_update',
          state: { game_id: 'g1', seq: 8, current_node_id: 13, origin_client_id: 'other-client' },
        }),
      } as MessageEvent);
      sockets[0].onmessage?.({
        data: JSON.stringify({ type: 'sound', data: { sound: 'stone2', after_node_id: 13 } }),
      } as MessageEvent);
    });
    expect(played).toEqual(['/assets/sounds/stone2.wav']);
  });

  it('isolates companion mode from PUT typography, PlayInputGuard calibration, and supports 3-tier fonts + mode switch', async () => {
    (window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__ = true;
    vi.stubGlobal('WebSocket', class { close() {} send() {} });
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes('/api/v1/kiosk-preferences/typography')) {
        if (init?.method === 'PUT') throw new Error('PUT typography must not be called in companion mode');
        return new Response(JSON.stringify({ font: 'wenkai', size: 'large' }), { status: 200 });
      }
      if (url.includes('/api/companion/launcher/status')) {
        return new Response(JSON.stringify({
          active_mode: 'xiangqi',
          generation: 2,
          switch_job: { state: 'completed', target: 'go', error: null },
        }), { status: 200 });
      }
      if (url.includes('/api/companion/launcher/switch')) {
        return new Response(JSON.stringify({ ok: true, accepted: true }), { status: 202 });
      }
      return new Response('{}', { status: 200 });
    });

    const Probe = () => {
      const { fontScale, setFontScale, switchMode } = useCompanion();
      const { setPreference } = useKioskTypography();
      return (
        <div>
          <span data-testid="font-scale">{fontScale}</span>
          <button onClick={() => setFontScale(28)}>字体28</button>
          <button onClick={() => setPreference({ size: 'small' })}>改字号</button>
          <button onClick={() => { void switchMode('go'); }}>切回围棋</button>
        </div>
      );
    };

    render(
      <MemoryRouter initialEntries={['/kiosk/play/ai/game/s1?companion=1']}>
        <CompanionProvider>
          <KioskTypographyProvider language="cn">
            <PlayInputGuard>
              <Probe />
            </PlayInputGuard>
          </KioskTypographyProvider>
        </CompanionProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByTestId('font-scale')).toHaveTextContent('20');
    fireEvent.click(screen.getByText('字体28'));
    expect(screen.getByTestId('font-scale')).toHaveTextContent('28');
    fireEvent.click(screen.getByText('改字号'));
    expect(fetchMock.mock.calls.some(([url, init]) => String(url).includes('typography') && init?.method === 'PUT')).toBe(false);

    fireEvent.click(screen.getByText('切回围棋'));
    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith('/api/companion/launcher/switch'))).toBe(true);
    });
  });

  it('CompanionShareModal fetches QR from :8095 on 7-inch kiosk and toggles demo AP', async () => {
    vi.stubGlobal('location', {
      protocol: 'http:',
      hostname: '127.0.0.1',
      port: '8081',
      host: '127.0.0.1:8081',
      search: '',
      pathname: '/kiosk/play',
    });
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === 'http://127.0.0.1:8095/api/companion/qr') {
        return new Response(JSON.stringify({
          pair_code: 'code123',
          pair_url: 'http://192.168.1.10:8095/companion/pair?t=code123',
          expires_in: 300,
          demo_ap: { active: false },
        }), { status: 200 });
      }
      if (url === 'http://127.0.0.1:8095/api/companion/demo-ap/start') {
        return new Response(JSON.stringify({ ok: true, active: true, ssid: 'SmartBox-Demo', ip: '10.42.0.1' }), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    });

    render(
      <MemoryRouter>
        <CompanionShareModal open onClose={() => {}} />
      </MemoryRouter>,
    );
    expect(await screen.findByText(/192\.168\.1\.10:8095\/companion\/pair\?t=code123/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '开启临时热点' }));
    await waitFor(() => {
      expect(fetchMock.mock.calls.some(([url]) => url === 'http://127.0.0.1:8095/api/companion/demo-ap/start')).toBe(true);
    });
  });

  it('syncs documentElement companionMode and companionFont across 20/24/28 and cleans up on unmount', async () => {
    (window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__ = true;
    vi.stubGlobal('WebSocket', class { close() {} send() {} });
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }));

    const FontControls = () => {
      const { setFontScale } = useCompanion();
      return (
        <div>
          <button onClick={() => setFontScale(24)}>24</button>
          <button onClick={() => setFontScale(28)}>28</button>
          <button onClick={() => setFontScale(20)}>20</button>
        </div>
      );
    };

    const { unmount } = render(
      <CompanionProvider>
        <FontControls />
      </CompanionProvider>,
    );

    await waitFor(() => {
      expect(document.documentElement.dataset.companionMode).toBe('1');
      expect(document.documentElement.dataset.companionFont).toBe('20');
    });

    fireEvent.click(screen.getByText('24'));
    expect(document.documentElement.dataset.companionFont).toBe('24');

    fireEvent.click(screen.getByText('28'));
    expect(document.documentElement.dataset.companionFont).toBe('28');

    fireEvent.click(screen.getByText('20'));
    expect(document.documentElement.dataset.companionFont).toBe('20');

    unmount();
    expect(document.documentElement.dataset.companionMode).toBeUndefined();
    expect(document.documentElement.dataset.companionFont).toBeUndefined();
  });

  it('renders companion-non-go-hub with data-companion-font when activeMode is xiangqi even if deviceAppearance is cached', async () => {
    (window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__ = true;
    vi.stubGlobal('WebSocket', class { close() {} send() {} });
    overrideSettingsReturn = {
      language: 'cn',
      setLanguage: vi.fn(),
      deviceAppearance: { language: 'zh', font: 'wenkai' },
      appearanceLoading: false,
      appearanceError: false,
      refreshAppearance: vi.fn(),
    };
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/api/companion/launcher/status')) {
        return new Response(JSON.stringify({
          active_mode: 'xiangqi',
          generation: 3,
          switch_job: { state: 'completed', target: 'xiangqi', error: null },
        }), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    });

    render(
      <MemoryRouter initialEntries={['/kiosk/play?companion=1']}>
        <KioskApp />
      </MemoryRouter>,
    );

    const hub = await screen.findByTestId('companion-non-go-hub');
    expect(hub).toBeInTheDocument();
    expect(hub).toHaveAttribute('data-companion-font', '20');
    expect(screen.getByText(/盒子当前处于「中国象棋」模式/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '特大 28px' }));
    expect(hub).toHaveAttribute('data-companion-font', '28');
  });

  it('apiFetch with URL input on :8081 routes /api/companion/* to :8095 with credentials include', async () => {
    vi.stubGlobal('location', {
      protocol: 'http:',
      hostname: '127.0.0.1',
      port: '8081',
      host: '127.0.0.1:8081',
      origin: 'http://127.0.0.1:8081',
      search: '',
      pathname: '/kiosk/play',
    });
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }));

    await apiFetch(new URL('http://127.0.0.1:8081/api/companion/qr'));

    expect(fetchMock).toHaveBeenCalledWith(
      'http://127.0.0.1:8095/api/companion/qr',
      expect.objectContaining({ credentials: 'include' }),
    );
  });

  it('auto-joins active game surface on companion landing and follows peer game_start events', async () => {
    (window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__ = true;
    overrideSettingsReturn = {
      language: 'cn',
      setLanguage: vi.fn(),
      deviceAppearance: { language: 'zh', font: 'wenkai' },
      appearanceLoading: false,
      appearanceError: false,
      refreshAppearance: vi.fn(),
    };
    const sockets: Array<{ onopen?: () => void; onmessage?: (e: { data: string }) => void; close: () => void; send: () => void }> = [];
    vi.stubGlobal('WebSocket', class {
      onopen?: () => void;
      onmessage?: (e: { data: string }) => void;
      close() {}
      send() {}
      constructor() {
        sockets.push(this);
      }
    });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/api/companion/surface')) {
        return new Response(JSON.stringify({
          mode: 'go',
          route: '/kiosk/play/ai/game/box-active-99',
          session_id: 'box-active-99',
          surface_seq: 4,
          intent: 'sync_focus',
          origin_client_id: 'box-primary',
        }), { status: 200 });
      }
      if (url.includes('/api/companion/launcher/status')) {
        return new Response(JSON.stringify({ active_mode: 'go', generation: 1 }), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    });

    function RouteSpy() {
      const { pathname, search } = window.location;
      return <div data-testid="route-spy">{pathname}{search}</div>;
    }

    const { useLocation } = await import('react-router-dom');
    function RouterPathSpy() {
      const loc = useLocation();
      return <div data-testid="router-loc">{loc.pathname}{loc.search}</div>;
    }

    const SurfaceProbe = () => (
      <MemoryRouter initialEntries={['/kiosk/play?companion=1']}>
        <CompanionProvider>
          <CompanionSurfaceSync />
          <RouterPathSpy />
        </CompanionProvider>
      </MemoryRouter>
    );

    render(<SurfaceProbe />);
    await waitFor(() => {
      expect(screen.getByTestId('router-loc').textContent).toBe('/kiosk/play/ai/game/box-active-99?companion=1');
    });

    expect(sockets.length).toBeGreaterThan(0);
    act(() => {
      sockets[0].onmessage?.({
        data: JSON.stringify({
          type: 'surface_state',
          payload: {
            mode: 'go',
            route: '/kiosk/play/ai/game/peer-next-100',
            session_id: 'peer-next-100',
            surface_seq: 5,
            intent: 'game_start',
            origin_client_id: 'another-tablet',
          },
        }),
      });
    });

    await waitFor(() => {
      expect(screen.getByTestId('router-loc').textContent).toBe('/kiosk/play/ai/game/peer-next-100?companion=1');
    });
    expect(RouteSpy).toBeTypeOf('function');
  });

  it('CompanionShareModal syncs current game focus on open and renders 2-column Demo AP controls', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes('/api/companion/qr')) {
        return new Response(JSON.stringify({
          pair_code: 'p-123',
          pair_url: 'http://192.168.1.10:8095/companion/pair?t=p-123',
          expires_in: 300,
          demo_ap: { active: false },
        }), { status: 200 });
      }
      if (url.includes('/api/companion/surface') && init?.method === 'POST') {
        return new Response(JSON.stringify({
          mode: 'go',
          route: '/kiosk/play/ai/game/live-42',
          session_id: 'live-42',
          surface_seq: 2,
          intent: 'sync_focus',
        }), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    });

    render(
      <MemoryRouter initialEntries={['/kiosk/play/ai/game/live-42']}>
        <CompanionProvider forceCompanion={false}>
          <CompanionShareModal open onClose={vi.fn()} />
        </CompanionProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText('开启临时热点')).toBeInTheDocument();
    expect(screen.getByText(/一次性配对码有效期 5 分钟/)).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/companion/surface',
      expect.objectContaining({ method: 'POST' }),
    );
  });

  it('fresh-boot 0->1 peer game_start navigates 7-inch primary box and non-landing companion without sync_focus interruption', async () => {
    const sockets: Array<{ onopen?: () => void; onmessage?: (e: { data: string }) => void; close: () => void; send: () => void }> = [];
    vi.stubGlobal('WebSocket', class {
      onopen?: () => void;
      onmessage?: (e: { data: string }) => void;
      close() {}
      send() {}
      constructor() {
        sockets.push(this);
      }
    });
    vi.stubGlobal('location', {
      protocol: 'http:',
      hostname: '127.0.0.1',
      port: '8081',
      host: '127.0.0.1:8081',
      origin: 'http://127.0.0.1:8081',
      search: '',
      pathname: '/kiosk/play',
    });
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes('/api/companion/surface')) {
        return new Response(JSON.stringify({
          mode: 'go',
          route: '/kiosk/play',
          surface_seq: 0,
          intent: 'sync_focus',
        }), { status: 200 });
      }
      return new Response('{}', { status: 200 });
    });

    const { useLocation } = await import('react-router-dom');
    function RouterPathSpy() {
      const loc = useLocation();
      return <div data-testid="fresh-loc">{loc.pathname}{loc.search}</div>;
    }

    const { unmount } = render(
      <MemoryRouter initialEntries={['/kiosk/play']}>
        <CompanionProvider>
          <CompanionSurfaceSync />
          <RouterPathSpy />
        </CompanionProvider>
      </MemoryRouter>,
    );

    // Wait for initial surface hydration (surface_seq === 0)
    await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
    await act(async () => { await Promise.resolve(); });

    // Peer starts game #1 (0 -> 1) -> 7" primary box must navigate!
    act(() => {
      sockets[0].onmessage?.({
        data: JSON.stringify({
          type: 'surface_state',
          payload: {
            mode: 'go',
            route: '/kiosk/play/ai/game/boot-first-1',
            session_id: 'boot-first-1',
            surface_seq: 1,
            intent: 'game_start',
            origin_client_id: 'companion-tablet',
          },
        }),
      });
    });

    await waitFor(() => {
      expect(screen.getByTestId('fresh-loc').textContent).toBe('/kiosk/play/ai/game/boot-first-1');
    });
    unmount();

    // Non-landing companion (/kiosk/tsumego?companion=1) with fresh-boot surface_seq=0:
    // ignores sync_focus (doesn't interrupt), follows game_start (0 -> 1)!
    sockets.length = 0;
    (window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__ = true;
    render(
      <MemoryRouter initialEntries={['/kiosk/tsumego?companion=1']}>
        <CompanionProvider>
          <CompanionSurfaceSync />
          <RouterPathSpy />
        </CompanionProvider>
      </MemoryRouter>,
    );
    await waitFor(() => expect(sockets.length).toBeGreaterThan(0));
    await act(async () => { await Promise.resolve(); });

    act(() => {
      sockets[0].onmessage?.({
        data: JSON.stringify({
          type: 'surface_state',
          payload: {
            mode: 'go',
            route: '/kiosk/play/ai/game/share-modal-2',
            surface_seq: 1,
            intent: 'sync_focus',
            origin_client_id: 'box-primary',
          },
        }),
      });
    });
    expect(screen.getByTestId('fresh-loc').textContent).toBe('/kiosk/tsumego?companion=1');

    act(() => {
      sockets[0].onmessage?.({
        data: JSON.stringify({
          type: 'surface_state',
          payload: {
            mode: 'go',
            route: '/kiosk/play/ai/game/boot-next-2',
            surface_seq: 2,
            intent: 'game_start',
            origin_client_id: 'box-primary',
          },
        }),
      });
    });
    await waitFor(() => {
      expect(screen.getByTestId('fresh-loc').textContent).toBe('/kiosk/play/ai/game/boot-next-2?companion=1');
    });
  });
});
