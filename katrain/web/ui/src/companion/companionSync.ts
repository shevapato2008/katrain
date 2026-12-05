const COMPANION_SESSION_KEY = 'smartbox_companion';
const COMPANION_CLIENT_ID_KEY = 'smartbox_companion_client_id';
const API_BASE_WHITELIST_RE = /^\/d\/[a-zA-Z0-9_-]+$/;

let memoryClientId: string | null = null;

export interface ActiveGameSyncState {
  sessionId: string;
  clientId: string;
  gameId?: string | null;
  seq?: number | null;
  onConflictState?: (state: unknown) => void;
}

const activeGameSyncBySession = new Map<string, ActiveGameSyncState>();

export function sanitizeApiBasePrefix(raw: unknown): string {
  return typeof raw === 'string' && API_BASE_WHITELIST_RE.test(raw) ? raw : '';
}

export function isCompanionRuntime(): boolean {
  if (typeof window === 'undefined') return false;
  if ((window as { __SMARTBOX_COMPANION__?: unknown }).__SMARTBOX_COMPANION__ === true) {
    return true;
  }
  try {
    const params = new URLSearchParams(window.location?.search ?? '');
    const flag = params.get('companion');
    if (flag === '1' || flag === 'true') {
      try {
        window.sessionStorage?.setItem(COMPANION_SESSION_KEY, '1');
      } catch {
        // Ignore storage errors in private mode.
      }
      return true;
    }
  } catch {
    // Ignore URL parsing errors.
  }
  try {
    return window.sessionStorage?.getItem(COMPANION_SESSION_KEY) === '1';
  } catch {
    return false;
  }
}

export function isPrimaryBoxPort8081(): boolean {
  if (typeof window === 'undefined' || isCompanionRuntime()) return false;
  return window.location?.hostname === '127.0.0.1' && window.location?.port === '8081';
}

export function getCompanionClientId(): string {
  if (typeof window !== 'undefined') {
    try {
      const existing = window.sessionStorage?.getItem(COMPANION_CLIENT_ID_KEY);
      if (existing) return existing;
    } catch {
      // Ignore storage read errors.
    }
  }
  if (!memoryClientId) {
    const uuid = typeof globalThis.crypto?.randomUUID === 'function'
      ? globalThis.crypto.randomUUID()
      : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
    memoryClientId = `client-${uuid}`;
  }
  if (typeof window !== 'undefined') {
    try {
      window.sessionStorage?.setItem(COMPANION_CLIENT_ID_KEY, memoryClientId);
    } catch {
      // Ignore storage write errors.
    }
  }
  return memoryClientId;
}

const COMPANION_WRITE_EXACT_PATHS = new Set([
  '/api/move',
  '/api/undo',
  '/api/redo',
  '/api/new-game',
  '/api/game/setup',
  '/api/edit-game',
  '/api/ai-move',
  '/api/player',
  '/api/player/swap',
  '/api/nav',
  '/api/resign',
  '/api/timeout',
  '/api/local/confirm',
]);

export function isCompanionWritePath(path: string): boolean {
  const cleanPath = path.split('?')[0];
  return COMPANION_WRITE_EXACT_PATHS.has(cleanPath) || cleanPath.startsWith('/api/count/');
}

export function setActiveGameSync(state: ActiveGameSyncState | null, prevSessionId?: string | null): void {
  if (prevSessionId && prevSessionId !== state?.sessionId) {
    activeGameSyncBySession.delete(prevSessionId);
  }
  if (!state) return;
  activeGameSyncBySession.set(state.sessionId, state);
}

export function clearActiveGameSync(sessionId: string | null | undefined): void {
  if (sessionId) activeGameSyncBySession.delete(sessionId);
}

export function getCompanionWriteHeaders(path: string, payload: unknown): Record<string, string> {
  if (!isCompanionWritePath(path)) return {};
  const sessionId = payload && typeof payload === 'object' && 'session_id' in payload
    ? (payload as { session_id?: unknown }).session_id
    : undefined;
  const sync = typeof sessionId === 'string' ? activeGameSyncBySession.get(sessionId) : undefined;
  if (!sync && !isCompanionRuntime()) return {};

  const headers: Record<string, string> = {
    'X-Companion-Client-Id': sync?.clientId || getCompanionClientId(),
  };
  if (sync?.gameId) {
    headers['X-Expected-Game-Id'] = sync.gameId;
  }
  if (typeof sync?.seq === 'number' && Number.isFinite(sync.seq)) {
    headers['X-Expected-Seq'] = String(sync.seq);
  }
  return headers;
}

export function notifySeqConflict(payload: unknown, state: unknown): void {
  if (!state) return;
  const sessionId = payload && typeof payload === 'object' && 'session_id' in payload
    ? (payload as { session_id?: unknown }).session_id
    : undefined;
  if (typeof sessionId === 'string') {
    activeGameSyncBySession.get(sessionId)?.onConflictState?.(state);
  }
}
