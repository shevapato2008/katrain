import { afterEach, describe, expect, it, vi } from 'vitest';
import { API } from '../../../api';

import type { VisionSyncEvent } from '../../hooks/useVisionSync';
import {
  classifyAdjacentRelocation,
  initialRecoveryState,
  reduceRecoveryState,
  type RecoveryState,
  type VisionPos,
} from './visionRecovery';

const event = (type: VisionSyncEvent['type'], data: Record<string, unknown> = {}): VisionSyncEvent => ({
  seq: 1,
  type,
  data,
});

const transition = (state: RecoveryState, type: VisionSyncEvent['type'], data = {}, nowMs = 1_000) =>
  reduceRecoveryState(state, { kind: 'vision_event', event: event(type, data), nowMs });

describe('classifyAdjacentRelocation', () => {
  it('classifies one adjacent same-color extra and missing stone', () => {
    expect(classifyAdjacentRelocation([[18, 4, 2]], [[18, 5, 2]])).toEqual({
      from: [18, 4],
      to: [18, 5],
      color: 2,
    });
  });

  it.each([
    { positions: [[18, 4, 1]], missing: [[18, 5, 2]], label: 'different colors' },
    { positions: [[18, 4, 2]], missing: [[18, 6, 2]], label: 'a non-adjacent pair' },
    { positions: [[18, 4, 2], [17, 4, 2]], missing: [[18, 5, 2]], label: 'multiple extras' },
  ] satisfies Array<{ positions: VisionPos[]; missing: VisionPos[]; label: string }>)(
    'does not guess for $label',
    ({ positions, missing }) => {
      expect(classifyAdjacentRelocation(positions, missing)).toBeNull();
    },
  );
});

describe('reduceRecoveryState', () => {
  it('suppresses only the exact pending extra for four seconds', () => {
    const pending = transition(initialRecoveryState, 'move_pending', { row: 4, col: 5, color: 2 }, 1_000);
    const suppressed = transition(
      pending,
      'illegal_change',
      { positions: [[4, 5, 2]], missing: [] },
      4_999,
    );

    expect(suppressed).toEqual(pending);
  });

  it.each([
    {
      positions: [[4, 5, 2], [9, 9, 1]],
      missing: [],
      label: 'another extra stone',
    },
    {
      positions: [[4, 5, 2]],
      missing: [[8, 8, 1]],
      label: 'a missing stone',
    },
    {
      positions: [[4, 5, 1]],
      missing: [],
      label: 'a different color',
    },
  ] satisfies Array<{ positions: VisionPos[]; missing: VisionPos[]; label: string }>)(
    'does not suppress when the mismatch includes $label',
    ({ positions, missing }) => {
      const pending = transition(initialRecoveryState, 'move_pending', { row: 4, col: 5, color: 2 }, 1_000);
      const next = transition(pending, 'illegal_change', { positions, missing }, 2_000);

      expect(next.blocking).toEqual({ kind: 'mismatch', positions, missing });
    },
  );

  it('releases suppression at the deadline', () => {
    const pending = transition(initialRecoveryState, 'move_pending', { row: 4, col: 5, color: 2 }, 1_000);
    const expired = reduceRecoveryState(pending, { kind: 'pending_deadline', nowMs: 5_000 });
    const next = transition(expired, 'illegal_change', { positions: [[4, 5, 2]], missing: [] }, 5_000);

    expect(expired.pending).toBeNull();
    expect(next.blocking).toEqual({ kind: 'mismatch', positions: [[4, 5, 2]], missing: [] });
  });

  it('keeps the submitted stone quiet while the platform reply is pending', () => {
    const platformPendingStone = { row: 4, col: 5, color: 2 };
    const expired = reduceRecoveryState(
      transition(initialRecoveryState, 'move_pending', platformPendingStone, 1_000),
      { kind: 'pending_deadline', nowMs: 5_000 },
    );
    const mismatch = reduceRecoveryState(expired, {
      kind: 'vision_event',
      event: event('illegal_change', { positions: [[4, 5, 2]], missing: [] }),
      nowMs: 20_000,
      platformPendingStone,
    });
    const suspected = reduceRecoveryState(mismatch, {
      kind: 'vision_event',
      event: event('ambiguous_stone', { row: 4, col: 5, color: 2 }),
      nowMs: 20_000,
      platformPendingStone,
    });
    expect(mismatch.blocking).toBeNull();
    expect(suspected.blocking).toBeNull();

    const otherCell = reduceRecoveryState(suspected, {
      kind: 'vision_event',
      event: event('illegal_change', { positions: [[4, 6, 2]], missing: [] }),
      nowMs: 20_000,
      platformPendingStone,
    });
    expect(otherCell.blocking).toEqual({ kind: 'mismatch', positions: [[4, 6, 2]], missing: [] });

    const wrongColor = reduceRecoveryState(suspected, {
      kind: 'vision_event',
      event: event('illegal_change', { positions: [[4, 5, 1]], missing: [] }),
      nowMs: 20_000,
      platformPendingStone,
    });
    expect(wrongColor.blocking).toEqual({ kind: 'mismatch', positions: [[4, 5, 1]], missing: [] });
  });

  it.each(['node_advanced', 'ambiguous_stone', 'capture_pending', 'board_lost', 'synced'] as const)(
    '%s clears a pending candidate',
    (kind) => {
      const pending = transition(initialRecoveryState, 'move_pending', { row: 4, col: 5, color: 2 });
      const next = kind === 'node_advanced'
        ? reduceRecoveryState(pending, { kind })
        : transition(
            pending,
            kind,
            kind === 'ambiguous_stone'
              ? { row: 4, col: 5, color: 2, unbacked: true }
              : kind === 'capture_pending'
                ? { positions: [[7, 8, 1]] }
                : {},
          );

      expect(next.pending).toBeNull();
    },
  );

  it('capture converts wire tuples and replaces ambiguous or mismatch recovery', () => {
    const ambiguous = transition(initialRecoveryState, 'ambiguous_stone', {
      row: 4,
      col: 5,
      color: 2,
      unbacked: false,
    });
    const capture = transition(ambiguous, 'capture_pending', { positions: [[7, 8, 1], [9, 10, 2]] });

    expect(capture.blocking).toEqual({
      kind: 'capture',
      positions: [
        { row: 7, col: 8, color: 1 },
        { row: 9, col: 10, color: 2 },
      ],
    });

    const mismatch = transition(initialRecoveryState, 'illegal_change', {
      positions: [[2, 2, 1]],
      missing: [],
    });
    expect(transition(mismatch, 'capture_pending', { positions: [[7, 8, 1]] }).blocking?.kind).toBe('capture');
  });

  it('ambiguous replaces mismatch but cannot displace capture', () => {
    const mismatch = transition(initialRecoveryState, 'illegal_change', {
      positions: [[2, 2, 1]],
      missing: [],
    });
    const ambiguous = transition(mismatch, 'ambiguous_stone', {
      row: 4,
      col: 5,
      color: 2,
      unbacked: true,
    });
    expect(ambiguous.blocking).toEqual({
      kind: 'stone',
      row: 4,
      col: 5,
      color: 2,
      unbacked: true,
    });

    const capture = transition(initialRecoveryState, 'capture_pending', { positions: [[7, 8, 1]] });
    expect(transition(capture, 'ambiguous_stone', { row: 4, col: 5 }).blocking).toEqual(capture.blocking);
  });

  it('captures_cleared relinquishes only capture ownership', () => {
    const capture = transition(initialRecoveryState, 'capture_pending', { positions: [[7, 8, 1]] });
    expect(transition(capture, 'captures_cleared').blocking).toBeNull();

    const stone = transition(initialRecoveryState, 'ambiguous_stone', { row: 4, col: 5, unbacked: false });
    expect(transition(stone, 'captures_cleared')).toEqual(stone);
  });

  it('classifies adjacent relocation as targeted stone recovery', () => {
    const next = transition(initialRecoveryState, 'illegal_change', {
      positions: [[18, 4, 2]],
      missing: [[18, 5, 2]],
    });

    expect(next.blocking).toEqual({
      kind: 'stone',
      row: 18,
      col: 5,
      color: 2,
      unbacked: true,
      from: [18, 4],
    });
  });

  it.each([
    { positions: [[18, 4, 2]], missing: [[18, 6, 2]] },
    { positions: [[18, 4, 2], [17, 4, 2]], missing: [[18, 5, 2]] },
  ] satisfies Array<{ positions: VisionPos[]; missing: VisionPos[] }>)(
    'keeps non-adjacent and multi-stone changes as a mismatch',
    ({ positions, missing }) => {
      expect(transition(initialRecoveryState, 'illegal_change', { positions, missing }).blocking).toEqual({
        kind: 'mismatch',
        positions,
        missing,
      });
    },
  );

  it('synced retains mismatch recovery while passive events leave it intact', () => {
    const mismatch = transition(initialRecoveryState, 'illegal_change', {
      positions: [[2, 2, 1]],
      missing: [],
    });
    expect(transition(mismatch, 'degraded')).toEqual(mismatch);
    expect(transition(mismatch, 'board_reacquired')).toEqual(mismatch);
    expect(transition(mismatch, 'synced')).toEqual(mismatch);
  });
  it('clears stale stone, conflict, and extra-only mismatch on node_advanced while retaining missing-stone mismatch and capture', () => {
    const stone = transition(initialRecoveryState, 'ambiguous_stone', { row: 4, col: 5, color: 1, unbacked: false });
    expect(reduceRecoveryState(stone, { kind: 'node_advanced' })).toEqual(initialRecoveryState);

    const conflict = transition(initialRecoveryState, 'move_conflict', {
      conflict_id: 'c-1',
      candidates: [[8, 4, 1], [2, 13, 1]],
      color: 1,
      expected_node_id: 10,
      binding_epoch: 3,
      expected_revision: 7,
      observation_seq: 42,
    });
    expect(conflict.blocking).toEqual({
      kind: 'conflict',
      conflictId: 'c-1',
      color: 1,
      candidates: [[8, 4], [2, 13]],
      expectedNodeId: 10,
      bindingEpoch: 3,
      expectedRevision: 7,
      observationSeq: 42,
    });
    expect(reduceRecoveryState(conflict, { kind: 'node_advanced' })).toEqual(initialRecoveryState);

    const extraMismatch = transition(initialRecoveryState, 'illegal_change', {
      positions: [[4, 5, 1]],
      missing: [],
    });
    expect(reduceRecoveryState(extraMismatch, { kind: 'node_advanced' })).toEqual(initialRecoveryState);

    const missingMismatch = transition(initialRecoveryState, 'illegal_change', {
      positions: [],
      missing: [[1, 4, 2]],
    });
    expect(reduceRecoveryState(missingMismatch, { kind: 'node_advanced' }).blocking).toEqual(missingMismatch.blocking);

    const capture = transition(initialRecoveryState, 'capture_pending', { positions: [[7, 8, 1]] });
    expect(reduceRecoveryState(capture, { kind: 'node_advanced' }).blocking).toEqual(capture.blocking);
  });

  it('keeps move_conflict active across synced, move_pending, and illegal_change, and rejects stale expected_node_id', () => {
    const stale = reduceRecoveryState(initialRecoveryState, {
      kind: 'vision_event',
      event: event('move_conflict', {
        conflict_id: 'c-stale',
        candidates: [[8, 4, 1], [2, 13, 1]],
        color: 1,
        expected_node_id: 9,
      }),
      nowMs: 1_000,
      currentNodeId: 10,
    });
    expect(stale.blocking).toBeNull();

    const conflict = reduceRecoveryState(initialRecoveryState, {
      kind: 'vision_event',
      event: event('move_conflict', {
        conflict_id: 'c-live',
        candidates: [[8, 4, 1], [2, 13, 1]],
        color: 1,
        expected_node_id: 10,
        binding_epoch: 2,
        expected_revision: 5,
        observation_seq: 99,
      }),
      nowMs: 1_000,
      currentNodeId: 10,
    });
    expect(conflict.blocking?.kind).toBe('conflict');
    expect(transition(conflict, 'synced').blocking).toEqual(conflict.blocking);
    expect(transition(conflict, 'move_pending', { row: 8, col: 4, color: 1 }).blocking).toEqual(conflict.blocking);
    expect(transition(conflict, 'illegal_change', { positions: [[8, 4, 1]], missing: [] }).blocking).toEqual(conflict.blocking);
    expect(transition(conflict, 'ambiguous_stone', { row: 8, col: 4, color: 1 }).blocking).toEqual(conflict.blocking);
    expect(reduceRecoveryState(conflict, { kind: 'node_advanced' }).blocking).toBeNull();
  });
});

it.each(['vision', 'platform'] as const)('shows actionable anomalies despite %s pending heuristics', source => {
  const pending = transition(initialRecoveryState, 'move_pending', { row: 4, col: 5, color: 2 }, 1_000);
  const next = reduceRecoveryState(pending, {
    kind: 'vision_event',
    event: event('illegal_change', { actionable: true, positions: [[4, 5, 2]], missing: [] }),
    nowMs: 2_000,
    platformPendingStone: source === 'platform' ? { row: 4, col: 5, color: 2 } : null,
  });
  expect(next.blocking).toEqual({ kind: 'mismatch', positions: [[4, 5, 2]], missing: [] });
  expect(transition(next, 'synced').blocking).toEqual(next.blocking);
  // Advancing the game node clears stale extra-only mismatches so an old node's
  // "accept as my move" dialog cannot be tapped on the next turn.
  expect(reduceRecoveryState(next, { kind: 'node_advanced' }).blocking).toBeNull();
});


describe('scoped vision recovery request', () => {
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });
  it('sends session and game scope while retaining legacy resets', async () => {
    const verified = { ok: true, recovery_id: 'r1', session_id: 's1', game_id: 'g1', current_node_id: 16 };
    const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => verified });
    vi.stubGlobal('fetch', fetch);
    await expect(API.visionVerifySync('s1', 'g1')).resolves.toEqual(verified);
    expect(fetch).toHaveBeenCalledWith('/api/v1/vision/sync/reset', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ adopt: 'digital', session_id: 's1', game_id: 'g1' }),
    }));
    await API.visionResetSync('physical');
    expect(fetch).toHaveBeenLastCalledWith('/api/v1/vision/sync/reset', expect.objectContaining({ body: JSON.stringify({ adopt: 'physical' }) }));
  });
  it('times out a lost POST response and aborts its request', async () => {
    vi.useFakeTimers();
    const fetch = vi.fn(() => new Promise(() => {}));
    vi.stubGlobal('fetch', fetch);
    const request = API.visionVerifySync('s1', 'g1');
    const failure = expect(request).rejects.toThrow(/超时/);
    await vi.advanceTimersByTimeAsync(10_000);
    await failure;
    expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
  });
});
