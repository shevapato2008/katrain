import { useState, useEffect, useRef, useCallback } from 'react';
import { API } from '../../api';
import { websocketUrl } from '../../utils/websocketUrl';

// ---- Types ----------------------------------------------------------------

export type SyncEventType =
  | 'board_diff'
  | 'setup_progress'
  | 'setup_complete'
  | 'sync_error'
  | 'move_detected'
  | 'board_reset'
  | 'move_confirmed'
  | 'degraded'
  | 'board_reacquired'
  | 'ambiguous_stone'
  | 'move_conflict'
  | 'capture_pending'
  | 'captures_cleared'
  | 'illegal_change'
  | 'board_lost'
  | 'move_pending'
  | 'synced';

export interface VisionSyncEvent {
  seq: number; // frontend-local monotonic sequence (survives MAX_EVENTS trimming)
  type: SyncEventType;
  data: Record<string, unknown>;
  session_id?: string;
  game_id?: string;
  sessionless?: boolean;
}

export interface UseVisionSyncOptions {
  /** Whether incoming WS events trigger React state updates (`all`) or dispatch only to `subscribe()` listeners (`none`). */
  publishEvents?: 'all' | 'none';
  /** Skip redundant React state updates for consecutive identical `synced` frames (listeners still receive every event). */
  coalesceIdleSynced?: boolean;
  /** Whether this hook manages vision bind/unbind lifecycle (false for read-only companion views). */
  manageBinding?: boolean;
}

export interface VisionSyncState {
  syncEvents: VisionSyncEvent[];
  latestEvent: VisionSyncEvent | null;
  setupProgress: { matched: number; total: number; missing: Array<[number, number]>; extra: Array<[number, number, number]> } | null;
  isSetupComplete: boolean;
  /** WS open. Consumers must not arm setup/move detection before this — the pump only
   *  fans out to already-registered connections, so events fired earlier are lost. */
  connected: boolean;
  bindState: 'idle' | 'preparing' | 'ready' | 'error';
  retryBind: () => Promise<boolean>;
  /** Subscribe synchronously to incoming filtered WS events without requiring a React page re-render. */
  subscribe: (listener: (event: VisionSyncEvent) => void) => () => void;
}

// ---- Hook ------------------------------------------------------------------

const MAX_EVENTS = 100;

export function useVisionSync(
  sessionId: string | null,
  onBound?: (sessionId: string) => void | Promise<void>,
  gameId?: string | number | null,
  enabled = true,
  options?: UseVisionSyncOptions,
): VisionSyncState {
  const manageBinding = options?.manageBinding ?? true;
  const publishEvents = options?.publishEvents ?? 'all';
  const coalesceIdleSynced = options?.coalesceIdleSynced ?? false;
  const publishEventsRef = useRef(publishEvents);
  publishEventsRef.current = publishEvents;
  const coalesceIdleSyncedRef = useRef(coalesceIdleSynced);
  coalesceIdleSyncedRef.current = coalesceIdleSynced;
  const [syncEvents, setSyncEvents] = useState<VisionSyncEvent[]>([]);
  const [latestEvent, setLatestEvent] = useState<VisionSyncEvent | null>(null);
  const [setupProgress, setSetupProgress] = useState<{ matched: number; total: number; missing: Array<[number, number]>; extra: Array<[number, number, number]> } | null>(null);
  const [isSetupComplete, setIsSetupComplete] = useState(false);
  const [connected, setConnected] = useState(false);
  const [bindState, setBindState] = useState<VisionSyncState['bindState']>(
    enabled && sessionId ? (manageBinding ? 'preparing' : 'ready') : 'idle',
  );
  const sessionIdRef = useRef(sessionId);
  sessionIdRef.current = sessionId;
  const gameIdRef = useRef(gameId);
  gameIdRef.current = gameId;
  const previousGameRef = useRef({ sessionId, gameId });
  const retryBindRef = useRef<() => Promise<boolean>>(async () => false);
  const retryBind = useCallback(() => retryBindRef.current(), []);
  const listenersRef = useRef(new Set<(event: VisionSyncEvent) => void>());
  const lastPublishedEventRef = useRef<VisionSyncEvent | null>(null);
  const subscribe = useCallback((listener: (event: VisionSyncEvent) => void) => {
    listenersRef.current.add(listener);
    return () => { listenersRef.current.delete(listener); };
  }, []);

  const onBoundRef = useRef(onBound);
  useEffect(() => { onBoundRef.current = onBound; }, [onBound]);
  const wsRef = useRef<WebSocket | null>(null);
  const nextSeqRef = useRef(0);

  const handleMessage = useCallback((event: MessageEvent) => {
    try {
      const raw = JSON.parse(event.data) as unknown;
      if (!raw || typeof raw !== 'object') return;
      const rawType = (raw as { type?: unknown }).type;
      if (rawType === 'pong' || rawType === 'vision_status') return;
      const parsed = raw as Omit<VisionSyncEvent, 'seq'>;
      if (parsed.sessionless && sessionIdRef.current !== null) return;
      if (parsed.session_id && parsed.session_id !== sessionIdRef.current) return;
      if (parsed.game_id && gameIdRef.current != null && gameIdRef.current !== '' && String(parsed.game_id) !== String(gameIdRef.current)) return;
      const evt: VisionSyncEvent = { ...parsed, seq: nextSeqRef.current++ };

      for (const listener of Array.from(listenersRef.current)) {
        try {
          listener(evt);
        } catch (err) {
          console.error('Vision sync listener failed', err);
        }
      }

      if (publishEventsRef.current === 'none') return;

      const prevPublished = lastPublishedEventRef.current;
      const isDuplicateSynced = coalesceIdleSyncedRef.current
        && evt.type === 'synced'
        && prevPublished?.type === 'synced'
        && (prevPublished.data?.expected_node_id ?? null) === (evt.data?.expected_node_id ?? null)
        && (prevPublished.data?.recovery_id ?? null) === (evt.data?.recovery_id ?? null)
        && (prevPublished.data?.ok ?? true) === (evt.data?.ok ?? true);
      if (isDuplicateSynced) return;

      lastPublishedEventRef.current = evt;
      setLatestEvent(evt);
      setSyncEvents(prev => {
        const next = [...prev, evt];
        return next.length > MAX_EVENTS ? next.slice(-MAX_EVENTS) : next;
      });

      if (evt.type === 'setup_progress') {
        const { matched, total, missing, extra } = evt.data as {
          matched: number; total: number;
          missing?: Array<[number, number]>; extra?: Array<[number, number, number]>;
        };
        setSetupProgress({ matched, total, missing: missing ?? [], extra: extra ?? [] });
      } else if (evt.type === 'setup_complete') {
        setIsSetupComplete(true);
        setSetupProgress(null);
      }
    } catch (err) {
      console.error('Failed to parse vision sync message', err);
    }
  }, []);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let currentSocket: WebSocket | null = null;
    const detach = (ws: WebSocket) => {
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
    };

    let binding = false;
    const bind = async () => {
      if (!manageBinding) {
        if (sessionId && !cancelled) setBindState('ready');
        return true;
      }
      if (!sessionId || binding || cancelled) return false;
      binding = true;
      const requestedGameId = gameIdRef.current;
      setBindState('preparing');
      try {
        await API.visionBind(sessionId);
        if (cancelled || requestedGameId !== gameIdRef.current) return false;
        await onBoundRef.current?.(sessionId);
        if (cancelled || requestedGameId !== gameIdRef.current) return false;
        setBindState('ready');
        return true;
      } catch (err) {
        if (!cancelled && requestedGameId === gameIdRef.current) setBindState('error');
        console.error('Vision bind failed', err);
        return false;
      } finally {
        binding = false;
        // A same-session game replacement can arrive while the previous bind awaits.
        // Complete the new game's normal bind instead of accepting the old response.
        if (!cancelled && requestedGameId !== gameIdRef.current) void bind();
      }
    };
    retryBindRef.current = bind;

    const connect = async () => {
      if (sessionId && manageBinding) await bind();
      else if (sessionId && !manageBinding && !cancelled) setBindState('ready');
      if (cancelled) return;

      /* `/ws/vision` 是盒端本地通道，服务端不鉴权（server.py 的 vision_websocket
         直接 accept），所以不传 token —— helper 在 token 缺席时不会拼空参数。 */
      const ws = new WebSocket(websocketUrl('/ws/vision'));
      wsRef.current = ws;
      currentSocket = ws;
      ws.onopen = () => { if (!cancelled) setConnected(true); };
      ws.onmessage = handleMessage;
      ws.onerror = (err) => console.error('Vision WebSocket error', err);
      ws.onclose = () => {
        if (cancelled || currentSocket !== ws) return;
        detach(ws);
        wsRef.current = null;
        setConnected(false);
        if (reconnectTimer === null) {
          reconnectTimer = setTimeout(() => {
            reconnectTimer = null;
            void connect();
          }, 1000);
        }
      };
    };

    connect();

    return () => {
      cancelled = true;
      retryBindRef.current = async () => false;
      if (reconnectTimer !== null) clearTimeout(reconnectTimer);
      if (currentSocket) {
        detach(currentSocket);
        currentSocket.close();
        if (wsRef.current === currentSocket) wsRef.current = null;
      }
      if (sessionId && manageBinding) {
        API.visionUnbind().catch((err) => console.error('Vision unbind failed during cleanup', err));
      }
      lastPublishedEventRef.current = null;
      setSyncEvents([]);
      setLatestEvent(null);
      setSetupProgress(null);
      setIsSetupComplete(false);
      setConnected(false);
      setBindState('idle');
    };
  }, [sessionId, handleMessage, enabled, manageBinding]);

  useEffect(() => {
    if (!enabled) return;
    const previous = previousGameRef.current;
    previousGameRef.current = { sessionId, gameId };
    if (sessionId && previous.sessionId === sessionId && previous.gameId !== gameId) {
      lastPublishedEventRef.current = null;
      setLatestEvent(null);
      setSyncEvents([]);
      setSetupProgress(null);
      setIsSetupComplete(false);
      if (manageBinding) {
        setBindState('preparing');
        void retryBindRef.current();
      } else {
        setBindState('ready');
      }
    }
  }, [sessionId, gameId, enabled, manageBinding]);

  return { syncEvents, latestEvent, setupProgress, isSetupComplete, connected, bindState, retryBind, subscribe };
}
