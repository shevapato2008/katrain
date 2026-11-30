import type { VisionSyncEvent } from '../../hooks/useVisionSync';

export type VisionPos = [number, number, number];
export type PendingStone = { row: number; col: number; color: number };

export type BlockingRecovery =
  | { kind: 'capture'; positions: Array<{ row: number; col: number; color: number }> }
  | {
      kind: 'conflict';
      conflictId: string;
      color: number;
      candidates: Array<[number, number]>;
      expectedNodeId?: number | null;
      bindingEpoch?: number;
      expectedRevision?: number;
      observationSeq?: number;
    }
  | {
      kind: 'stone';
      row: number;
      col: number;
      color?: number;
      unbacked: boolean;
      from?: [number, number];
      expectedNodeId?: number | null;
      bindingEpoch?: number;
      expectedRevision?: number;
      observationSeq?: number;
    }
  | { kind: 'mismatch'; positions: VisionPos[]; missing: VisionPos[] };

export interface RecoveryState {
  pending: { row: number; col: number; color: number; expiresAt: number } | null;
  blocking: BlockingRecovery | null;
}

export type RecoveryAction =
  | {
      kind: 'vision_event';
      event: VisionSyncEvent;
      nowMs: number;
      platformPendingStone?: PendingStone | null;
      currentNodeId?: number | null;
    }
  | { kind: 'node_advanced' }
  | { kind: 'pending_deadline'; nowMs: number };

export const initialRecoveryState: RecoveryState = {
  pending: null,
  blocking: null,
};

const PENDING_WINDOW_MS = 4_000;

export function classifyAdjacentRelocation(
  positions: VisionPos[],
  missing: VisionPos[],
): { from: [number, number]; to: [number, number]; color: number } | null {
  if (positions.length !== 1 || missing.length !== 1) return null;

  const [fromRow, fromCol, fromColor] = positions[0];
  const [toRow, toCol, toColor] = missing[0];
  const distance = Math.max(Math.abs(fromRow - toRow), Math.abs(fromCol - toCol));
  if (fromColor !== toColor || distance !== 1) return null;

  return {
    from: [fromRow, fromCol],
    to: [toRow, toCol],
    color: fromColor,
  };
}

function isExactPendingMismatch(
  pending: PendingStone,
  positions: VisionPos[],
  missing: VisionPos[],
): boolean {
  return positions.length === 1
    && missing.length === 0
    && positions[0][0] === pending.row
    && positions[0][1] === pending.col
    && positions[0][2] === pending.color;
}

export function reduceRecoveryState(state: RecoveryState, action: RecoveryAction): RecoveryState {
  if (action.kind === 'node_advanced') {
    const clearBlocking =
      state.blocking?.kind === 'stone'
      || state.blocking?.kind === 'conflict'
      || (state.blocking?.kind === 'mismatch'
        && state.blocking.positions.length > 0
        && state.blocking.missing.length === 0);
    if (state.pending === null && !clearBlocking) return state;
    return {
      pending: null,
      blocking: clearBlocking ? null : state.blocking,
    };
  }

  if (action.kind === 'pending_deadline') {
    if (state.pending === null || action.nowMs < state.pending.expiresAt) return state;
    return { ...state, pending: null };
  }

  const { event, nowMs } = action;

  if (event.type === 'move_pending') {
    if (state.blocking?.kind === 'conflict') return state;
    const { row, col, color } = event.data as { row: number; col: number; color: number };
    return {
      ...state,
      pending: { row, col, color, expiresAt: nowMs + PENDING_WINDOW_MS },
    };
  }

  if (event.type === 'synced') {
    // A placement-only sync is a verification trigger, never proof that the
    // active mismatch or conflict and the client's recorded game are both current.
    if (state.blocking?.kind === 'mismatch' || state.blocking?.kind === 'conflict') {
      return state.pending === null ? state : { ...state, pending: null };
    }
    return initialRecoveryState;
  }

  if (event.type === 'board_lost') {
    return state.pending === null ? state : { ...state, pending: null };
  }

  if (event.type === 'capture_pending') {
    const positions = (event.data.positions as VisionPos[] | undefined) ?? [];
    return {
      pending: null,
      blocking: {
        kind: 'capture',
        positions: positions.map(([row, col, color]) => ({ row, col, color })),
      },
    };
  }

  if (event.type === 'captures_cleared') {
    if (state.blocking?.kind !== 'capture') return state;
    return { ...state, blocking: null };
  }

  if (event.type === 'move_conflict') {
    const rawExpectedNodeId = event.data.expected_node_id;
    const expectedNodeId = typeof rawExpectedNodeId === 'number' ? rawExpectedNodeId
      : rawExpectedNodeId === null ? null : undefined;
    if (typeof expectedNodeId === 'number' && typeof action.currentNodeId === 'number'
      && expectedNodeId !== action.currentNodeId) {
      return state;
    }
    if (state.blocking?.kind === 'capture') {
      return state.pending === null ? state : { ...state, pending: null };
    }
    const rawCandidates = Array.isArray(event.data.candidates) ? event.data.candidates : [];
    const seen = new Set<string>();
    const candidates: Array<[number, number]> = [];
    let inferredColor: number | undefined;
    for (const item of rawCandidates) {
      if (!Array.isArray(item) || item.length < 2) continue;
      const r = Number(item[0]);
      const c = Number(item[1]);
      if (!Number.isInteger(r) || !Number.isInteger(c)) continue;
      if (inferredColor === undefined && item.length >= 3 && typeof item[2] === 'number') {
        inferredColor = item[2];
      }
      const key = `${r}:${c}`;
      if (seen.has(key)) continue;
      seen.add(key);
      candidates.push([r, c]);
    }
    if (candidates.length === 0) return state;
    const conflictId = typeof event.data.conflict_id === 'string' && event.data.conflict_id.trim()
      ? event.data.conflict_id
      : `conflict-${event.seq}`;
    const color = typeof event.data.color === 'number' ? event.data.color : (inferredColor ?? 1);
    const bindingEpoch = typeof event.data.binding_epoch === 'number' ? event.data.binding_epoch : undefined;
    const expectedRevision = typeof event.data.expected_revision === 'number' ? event.data.expected_revision : undefined;
    const observationSeq = typeof event.data.observation_seq === 'number' ? event.data.observation_seq : undefined;
    return {
      pending: null,
      blocking: {
        kind: 'conflict',
        conflictId,
        color,
        candidates,
        ...(expectedNodeId !== undefined ? { expectedNodeId } : {}),
        ...(bindingEpoch !== undefined ? { bindingEpoch } : {}),
        ...(expectedRevision !== undefined ? { expectedRevision } : {}),
        ...(observationSeq !== undefined ? { observationSeq } : {}),
      },
    };
  }

  if (event.type === 'ambiguous_stone') {
    const { row, col, color, unbacked, expected_node_id, binding_epoch, expected_revision, observation_seq } = event.data as {
      row: number;
      col: number;
      color?: number;
      unbacked?: boolean;
      expected_node_id?: number | null;
      binding_epoch?: number;
      expected_revision?: number;
      observation_seq?: number;
    };
    if (typeof expected_node_id === 'number' && typeof action.currentNodeId === 'number'
      && expected_node_id !== action.currentNodeId) {
      return state;
    }
    if (action.platformPendingStone?.row === row && action.platformPendingStone.col === col
      && action.platformPendingStone.color === color) return state;
    if (state.blocking?.kind === 'capture' || state.blocking?.kind === 'conflict') {
      return state.pending === null ? state : { ...state, pending: null };
    }
    return {
      pending: null,
      blocking: {
        kind: 'stone',
        row,
        col,
        ...(typeof color === 'number' ? { color } : {}),
        unbacked: Boolean(unbacked),
        ...(typeof expected_node_id === 'number' || expected_node_id === null ? { expectedNodeId: expected_node_id } : {}),
        ...(typeof binding_epoch === 'number' ? { bindingEpoch: binding_epoch } : {}),
        ...(typeof expected_revision === 'number' ? { expectedRevision: expected_revision } : {}),
        ...(typeof observation_seq === 'number' ? { observationSeq: observation_seq } : {}),
      },
    };
  }

  if (event.type === 'illegal_change') {
    const positions = (event.data.positions as VisionPos[] | undefined) ?? [];
    const missing = (event.data.missing as VisionPos[] | undefined) ?? [];

    // New comparators already excluded the exact in-flight point. Their mature
    // anomaly must stay visible even while the platform's uncertain send is pending.
    const actionable = event.data.actionable === true;
    if (
      !actionable
      && action.platformPendingStone
      && isExactPendingMismatch(action.platformPendingStone, positions, missing)
    ) {
      return state;
    }

    if (
      !actionable
      && state.pending
      && nowMs < state.pending.expiresAt
      && isExactPendingMismatch(state.pending, positions, missing)
    ) {
      return state;
    }

    if (state.blocking?.kind === 'capture' || state.blocking?.kind === 'stone' || state.blocking?.kind === 'conflict') return state;

    const relocation = classifyAdjacentRelocation(positions, missing);
    if (relocation) {
      return {
        ...state,
        blocking: {
          kind: 'stone',
          row: relocation.to[0],
          col: relocation.to[1],
          color: relocation.color,
          unbacked: true,
          from: relocation.from,
        },
      };
    }

    if (state.blocking?.kind === 'mismatch'
      && JSON.stringify([state.blocking.positions, state.blocking.missing]) === JSON.stringify([positions, missing])) return state;
    return { ...state, blocking: { kind: 'mismatch', positions, missing } };
  }

  return state;
}
