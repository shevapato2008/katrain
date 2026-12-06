import { isPrimaryBoxPort8081, sanitizeApiBasePrefix } from '../companion/companionSync';

function boxCompanionGatewayOrigin(): string {
  const proto = typeof window !== 'undefined' && window.location?.protocol ? window.location.protocol : 'http:';
  return `${proto}//127.0.0.1:8095`;
}

export function resolveApiUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  const normalized = path.startsWith('/') ? path : `/${path}`;
  if (isPrimaryBoxPort8081() && normalized.startsWith('/api/companion/')) {
    return `${boxCompanionGatewayOrigin()}${normalized}`;
  }
  const prefix = typeof window !== 'undefined'
    ? sanitizeApiBasePrefix((window as { __SMARTBOX_API_BASE__?: unknown }).__SMARTBOX_API_BASE__)
    : '';
  return `${prefix}${normalized}`;
}

export function resolveCompanionHostUrl(path: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  const normalized = path.startsWith('/') ? path : `/${path}`;
  if (isPrimaryBoxPort8081()) {
    return `${boxCompanionGatewayOrigin()}${normalized}`;
  }
  return resolveApiUrl(normalized);
}

function getWindowOrigin(): string | null {
  if (typeof window === 'undefined' || !window.location) return null;
  if (window.location.origin) return window.location.origin;
  if (window.location.protocol && window.location.host) {
    return `${window.location.protocol}//${window.location.host}`;
  }
  return null;
}

function fetchResolved(resolved: string, init?: RequestInit): Promise<Response> {
  if (resolved.startsWith(`${boxCompanionGatewayOrigin()}/`) && !init?.credentials) {
    return fetch(resolved, { ...init, credentials: 'include' });
  }
  return init === undefined ? fetch(resolved) : fetch(resolved, init);
}

export function apiFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  if (typeof input === 'string') {
    return fetchResolved(resolveApiUrl(input), init);
  }
  const windowOrigin = getWindowOrigin();
  if (input instanceof URL && windowOrigin && input.origin === windowOrigin) {
    return fetchResolved(resolveApiUrl(`${input.pathname}${input.search}${input.hash}`), init);
  }
  return init === undefined ? fetch(input) : fetch(input, init);
}
