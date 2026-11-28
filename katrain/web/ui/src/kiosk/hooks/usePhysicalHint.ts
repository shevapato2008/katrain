import { useCallback, useEffect, useLayoutEffect, useRef } from 'react';
import { API, type HintLease } from '../../api';

let browserChannel: string | undefined;
let nextRevision = 0;

/** Keep pending and displayed hardware requests under the same cancellable lease. */
export function usePhysicalHint(scope: string | null, token?: string | null) {
  const current = useRef<{ lease: HintLease; token?: string | null } | null>(null);
  const release = useCallback(() => {
    const previous = current.current;
    current.current = null;
    if (previous) void API.hintDismiss(previous.lease, previous.token).catch(() => undefined);
  }, []);

  useLayoutEffect(() => release, [scope, token, release]);

  const claim = useCallback(() => {
    if (scope == null || !globalThis.crypto?.randomUUID) return undefined;
    release();
    browserChannel ??= globalThis.crypto.randomUUID();
    const lease = { channel: browserChannel, revision: ++nextRevision };
    current.current = { lease, token };
    return lease;
  }, [scope, token, release]);
  return { claim, release };
}

export function usePhysicalReportHint(
  kind: 'personal' | 'professional', reportId: number | null, moveNumber: number,
  enabled: boolean, token?: string | null,
) {
  const scope = enabled && reportId != null ? `${kind}:${reportId}:${moveNumber}` : null;
  const { claim } = usePhysicalHint(scope, token);
  useEffect(() => {
    if (!scope || reportId == null) return;
    // Cursor dragging can visit many intermediate positions. Release lamps
    // immediately, then read saved candidates only for the settled position.
    const timer = window.setTimeout(() => {
      const lease = claim();
      if (lease) void API.hintShow({ kind, report_id: reportId, move_number: moveNumber, lease }, token).catch(() => undefined);
    }, 120);
    return () => window.clearTimeout(timer);
  }, [claim, kind, moveNumber, reportId, scope, token]);
}
