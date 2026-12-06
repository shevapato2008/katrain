import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from 'react';
import { apiFetch } from '../utils/apiBase';
import { websocketUrl } from '../utils/websocketUrl';
import { getCompanionClientId, isCompanionRuntime, isPrimaryBoxPort8081 } from './companionSync';

export type CompanionFontScale = 20 | 24 | 28;

export interface CompanionMediaState {
  remote_media_playing: boolean;
  active_client_id?: string | null;
  lesson_id?: string | null;
  title?: string | null;
}

export interface CompanionSurfaceState {
  mode: string;
  route: string;
  session_id?: string | null;
  game_id?: string | null;
  surface_seq: number;
  intent?: 'sync_focus' | 'game_start' | 'mode_switch';
  origin_client_id?: string | null;
  updated_at?: number;
}

export type CompanionModeId = 'go' | 'xiangqi' | 'chess' | 'gomoku' | 'hermes';

export function companionAppHandoffUrl(mode: CompanionModeId): string {
  const pathname = typeof window !== 'undefined' ? window.location.pathname : '';
  const match = /^\/d\/([^/]+)(?:\/|$)/.exec(pathname);
  const prefix = match ? `/d/${encodeURIComponent(decodeURIComponent(match[1]))}` : '';
  if (mode === 'go') return `${prefix}/kiosk/play?companion=1`;
  return `${prefix}/app/${mode}/?companion=1`;
}

export interface CompanionModeOption {
  id: CompanionModeId;
  label: string;
  enLabel: string;
  description: string;
}

export interface CompanionLauncherStatus {
  active_mode?: string | null;
  generation?: number | null;
  switch_job?: {
    state?: 'idle' | 'switching' | 'completed' | 'failed';
    target?: string | null;
    error?: string | null;
  };
}

export interface CompanionContextValue {
  isCompanion: boolean;
  clientId: string;
  fontScale: CompanionFontScale;
  setFontScale: (scale: CompanionFontScale) => void;
  mediaState: CompanionMediaState;
  reportMediaPlaying: (playing: boolean, lessonId?: string, title?: string) => Promise<void>;
  releaseRemoteMedia: () => Promise<void>;
  activeSurface: CompanionSurfaceState;
  surfaceHydrated: boolean;
  updateSurface: (update: {
    mode?: string;
    route: string;
    session_id?: string | null;
    game_id?: string | null;
    intent?: 'sync_focus' | 'game_start' | 'mode_switch';
  }) => Promise<CompanionSurfaceState | null>;
  modes: readonly CompanionModeOption[];
  switchMode: (target: CompanionModeId, route?: string) => Promise<boolean>;
  launcherStatus: CompanionLauncherStatus | null;
  switchingMode: CompanionModeId | null;
  switchError: string | null;
  refreshLauncherStatus: () => Promise<CompanionLauncherStatus | null>;
  wsConnected: boolean;
}

const FONT_SCALE_STORAGE_KEY = 'smartbox_companion_font_scale';

export const COMPANION_MODES: readonly CompanionModeOption[] = [
  { id: 'go', label: '围棋', enLabel: 'Go', description: 'AI 对弈 · 死活训练 · 互动课程 · 复盘' },
  { id: 'xiangqi', label: '中国象棋', enLabel: 'Xiangqi', description: '切换盒子到中国象棋大厅' },
  { id: 'chess', label: '国际象棋', enLabel: 'Chess', description: '切换盒子到国际象棋大厅' },
  { id: 'gomoku', label: '五子棋', enLabel: 'Gomoku', description: '切换盒子到五子棋大厅' },
  { id: 'hermes', label: 'AI 助手', enLabel: 'Hermes', description: '切换盒子到 AI 助教助手' },
];

const DEFAULT_MEDIA_STATE: CompanionMediaState = {
  remote_media_playing: false,
  active_client_id: null,
  lesson_id: null,
  title: null,
};

const DEFAULT_SURFACE_STATE: CompanionSurfaceState = {
  mode: 'go',
  route: '/kiosk/play',
  session_id: null,
  game_id: null,
  surface_seq: 0,
  intent: 'sync_focus',
  origin_client_id: null,
};

function readSavedFontScale(): CompanionFontScale {
  if (typeof window === 'undefined') return 20;
  try {
    const raw = window.localStorage?.getItem(FONT_SCALE_STORAGE_KEY);
    if (raw === '20' || raw === '24' || raw === '28') {
      return Number(raw) as CompanionFontScale;
    }
  } catch {
    // Ignore storage read errors.
  }
  return 20;
}

const fallbackContext: CompanionContextValue = {
  isCompanion: false,
  clientId: 'default-client',
  fontScale: 20,
  setFontScale: () => {},
  mediaState: DEFAULT_MEDIA_STATE,
  reportMediaPlaying: async () => {},
  releaseRemoteMedia: async () => {},
  activeSurface: DEFAULT_SURFACE_STATE,
  surfaceHydrated: false,
  updateSurface: async () => null,
  modes: COMPANION_MODES,
  switchMode: async () => false,
  launcherStatus: null,
  switchingMode: null,
  switchError: null,
  refreshLauncherStatus: async () => null,
  wsConnected: false,
};

const CompanionContext = createContext<CompanionContextValue>(fallbackContext);

export function useCompanion(): CompanionContextValue {
  return useContext(CompanionContext);
}

export function CompanionProvider({
  children,
  initialMediaState,
  initialSurfaceState,
  forceCompanion,
}: {
  children: ReactNode;
  initialMediaState?: CompanionMediaState;
  initialSurfaceState?: CompanionSurfaceState;
  forceCompanion?: boolean;
}) {
  const isCompanion = forceCompanion ?? isCompanionRuntime();
  const [clientId] = useState(() => getCompanionClientId());
  const [fontScale, setFontScaleState] = useState<CompanionFontScale>(readSavedFontScale);
  const [mediaState, setMediaState] = useState<CompanionMediaState>(initialMediaState ?? DEFAULT_MEDIA_STATE);
  const [activeSurface, setActiveSurface] = useState<CompanionSurfaceState>(initialSurfaceState ?? DEFAULT_SURFACE_STATE);
  const [surfaceHydrated, setSurfaceHydrated] = useState<boolean>(Boolean(initialSurfaceState || initialMediaState));
  const [launcherStatus, setLauncherStatus] = useState<CompanionLauncherStatus | null>(null);
  const [switchingMode, setSwitchingMode] = useState<CompanionModeId | null>(null);
  const [switchError, setSwitchError] = useState<string | null>(null);
  const [wsConnected, setWsConnected] = useState(false);

  const wsRef = useRef<WebSocket | null>(null);
  const activeSurfaceRef = useRef(activeSurface);
  activeSurfaceRef.current = activeSurface;
  const mediaStateRef = useRef(mediaState);
  mediaStateRef.current = mediaState;

  const setFontScale = useCallback((scale: CompanionFontScale) => {
    setFontScaleState(scale);
    try {
      window.localStorage?.setItem(FONT_SCALE_STORAGE_KEY, String(scale));
    } catch {
      // Ignore storage write errors.
    }
  }, []);

  useEffect(() => {
    if (typeof document === 'undefined' || !isCompanion) return;
    document.documentElement.dataset.companionMode = '1';
    document.documentElement.dataset.companionFont = String(fontScale);
    return () => {
      delete document.documentElement.dataset.companionMode;
      delete document.documentElement.dataset.companionFont;
    };
  }, [isCompanion, fontScale]);

  const refreshLauncherStatus = useCallback(async (): Promise<CompanionLauncherStatus | null> => {
    if (!isCompanion && !isPrimaryBoxPort8081()) return null;
    try {
      const response = await apiFetch('/api/companion/launcher/status', { cache: 'no-store' });
      if (!response.ok) return null;
      const data = (await response.json()) as CompanionLauncherStatus;
      setLauncherStatus(data);
      return data;
    } catch {
      return null;
    }
  }, [isCompanion]);

  useEffect(() => {
    if (initialMediaState) return;
    if (!isCompanion && !isPrimaryBoxPort8081()) return;

    let disposed = false;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let currentWs: WebSocket | null = null;

    const loadInitial = async () => {
      try {
        const [mediaRes, surfaceRes] = await Promise.all([
          apiFetch('/api/companion/media', { cache: 'no-store' }),
          apiFetch('/api/companion/surface', { cache: 'no-store' }),
        ]);
        if (!disposed && mediaRes.ok) {
          setMediaState((await mediaRes.json()) as CompanionMediaState);
        }
        if (!disposed && surfaceRes.ok) {
          setActiveSurface((await surfaceRes.json()) as CompanionSurfaceState);
        }
      } catch {
        // Companion gateway may not be running in dev environments.
      } finally {
        if (!disposed) {
          setSurfaceHydrated(true);
        }
      }
      if (isCompanion && !disposed) {
        void refreshLauncherStatus();
      }
    };

    const connect = () => {
      if (disposed || typeof WebSocket === 'undefined') return;
      const ws = new WebSocket(websocketUrl(`/ws/companion/events?client_id=${encodeURIComponent(clientId)}`));
      currentWs = ws;
      wsRef.current = ws;

      ws.onopen = () => {
        if (disposed || wsRef.current !== ws) return;
        setWsConnected(true);
        try {
          ws.send(JSON.stringify({ type: 'sync' }));
        } catch {
          // Ignore sync send error.
        }
      };

      ws.onmessage = (event) => {
        if (disposed || wsRef.current !== ws) return;
        try {
          const msg = JSON.parse(event.data) as { type?: string; payload?: unknown };
          if (msg.type === 'media_state' && msg.payload && typeof msg.payload === 'object') {
            setMediaState(msg.payload as CompanionMediaState);
          } else if (msg.type === 'surface_state' && msg.payload && typeof msg.payload === 'object') {
            setActiveSurface(msg.payload as CompanionSurfaceState);
            setSurfaceHydrated(true);
          } else if (msg.type === 'launcher_status' && msg.payload && typeof msg.payload === 'object') {
            setLauncherStatus(msg.payload as CompanionLauncherStatus);
          }
        } catch {
          // Ignore malformed event frames.
        }
      };

      ws.onclose = () => {
        if (wsRef.current === ws) wsRef.current = null;
        if (disposed) return;
        setWsConnected(false);
        reconnectTimer = setTimeout(connect, 2000);
      };

      ws.onerror = () => {
        // onclose handles reconnect.
      };
    };

    void loadInitial();
    connect();

    return () => {
      disposed = true;
      setWsConnected(false);
      if (reconnectTimer !== null) clearTimeout(reconnectTimer);
      if (currentWs) {
        if (wsRef.current === currentWs) wsRef.current = null;
        currentWs.close();
      }
    };
  }, [isCompanion, clientId, initialMediaState, refreshLauncherStatus]);

  // Keep media heartbeat alive while this companion owns remote playback.
  useEffect(() => {
    if (!isCompanion || !mediaState.remote_media_playing || mediaState.active_client_id !== clientId) return;
    const interval = setInterval(() => {
      const ws = wsRef.current;
      if (ws && ws.readyState === WebSocket.OPEN) {
        try {
          ws.send(JSON.stringify({ type: 'media_heartbeat', client_id: clientId }));
          return;
        } catch {
          // Fallback to HTTP heartbeat below.
        }
      }
      void apiFetch('/api/companion/media', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ playing: true, client_id: clientId, heartbeat: true }),
      }).catch(() => undefined);
    }, 5000);
    return () => clearInterval(interval);
  }, [isCompanion, mediaState.remote_media_playing, mediaState.active_client_id, clientId]);

  const reportMediaPlaying = useCallback(async (playing: boolean, lessonId?: string, title?: string) => {
    try {
      const response = await apiFetch('/api/companion/media', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          playing,
          client_id: playing ? clientId : (isCompanion ? clientId : null),
          lesson_id: lessonId ?? null,
          title: title ?? null,
        }),
      });
      if (response.ok) {
        setMediaState((await response.json()) as CompanionMediaState);
      }
    } catch {
      // Advisory media sync; never block playback UI.
    }
  }, [clientId, isCompanion]);

  const releaseRemoteMedia = useCallback(async () => {
    try {
      const response = await apiFetch('/api/companion/media', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          playing: false,
          client_id: mediaStateRef.current.active_client_id ?? null,
        }),
      });
      if (response.ok) {
        setMediaState((await response.json()) as CompanionMediaState);
      }
    } catch {
      // Ignore network errors.
    }
  }, []);

  const updateSurface = useCallback(async (update: {
    mode?: string;
    route: string;
    session_id?: string | null;
    game_id?: string | null;
    intent?: 'sync_focus' | 'game_start' | 'mode_switch';
  }): Promise<CompanionSurfaceState | null> => {
    const sendOnce = async (expectedSeq: number) => apiFetch('/api/companion/surface', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        mode: update.mode ?? activeSurfaceRef.current.mode ?? 'go',
        route: update.route,
        session_id: update.session_id ?? null,
        game_id: update.game_id ?? null,
        expected_surface_seq: expectedSeq,
        intent: update.intent ?? 'sync_focus',
        origin_client_id: clientId,
      }),
    });

    try {
      let response = await sendOnce(activeSurfaceRef.current.surface_seq);
      if (response.status === 409) {
        const conflict = (await response.json()) as { current_surface_seq?: number; surface?: CompanionSurfaceState };
        if (conflict.surface) setActiveSurface(conflict.surface);
        if (typeof conflict.current_surface_seq === 'number') {
          response = await sendOnce(conflict.current_surface_seq);
        }
      }
      if (!response.ok) return null;
      const updated = (await response.json()) as CompanionSurfaceState;
      setActiveSurface(updated);
      return updated;
    } catch {
      return null;
    }
  }, [clientId]);

  const switchMode = useCallback(async (target: CompanionModeId, route?: string): Promise<boolean> => {
    setSwitchingMode(target);
    setSwitchError(null);
    try {
      const response = await apiFetch('/api/companion/launcher/switch', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          target,
          expected_generation: launcherStatus?.generation ?? undefined,
          ...(route ? { route } : {}),
        }),
      });
      if (!response.ok) {
        const errBody = await response.json().catch(() => ({})) as { error?: string; detail?: string };
        setSwitchError(errBody.error || errBody.detail || `切换失败 (${response.status})`);
        return false;
      }
      for (let i = 0; i < 20; i += 1) {
        await new Promise(resolve => setTimeout(resolve, 400));
        const st = await refreshLauncherStatus();
        if (st?.switch_job?.state === 'completed') {
          return true;
        }
        if (st?.switch_job?.state === 'failed') {
          setSwitchError(st.switch_job.error || '模式切换失败');
          return false;
        }
      }
      return true;
    } catch {
      setSwitchError('无法连接智星盒网关');
      return false;
    } finally {
      setSwitchingMode(null);
    }
  }, [launcherStatus?.generation, refreshLauncherStatus]);

  const value = useMemo<CompanionContextValue>(() => ({
    isCompanion,
    clientId,
    fontScale,
    setFontScale,
    mediaState,
    reportMediaPlaying,
    releaseRemoteMedia,
    activeSurface,
    surfaceHydrated,
    updateSurface,
    modes: COMPANION_MODES,
    switchMode,
    launcherStatus,
    switchingMode,
    switchError,
    refreshLauncherStatus,
    wsConnected,
  }), [
    isCompanion,
    clientId,
    fontScale,
    setFontScale,
    mediaState,
    reportMediaPlaying,
    releaseRemoteMedia,
    activeSurface,
    surfaceHydrated,
    updateSurface,
    switchMode,
    launcherStatus,
    switchingMode,
    switchError,
    refreshLauncherStatus,
    wsConnected,
  ]);

  return (
    <CompanionContext.Provider value={value}>
      {children}
    </CompanionContext.Provider>
  );
}
