// Hook-level IO smoke tests for usePhysicalTsumego: seq-queue no-loss/no-reprocess,
// physical move → placeStone wiring, hint pause gating, and unmount cleanup.
// The pure reducer's phase logic is covered by physicalTsumegoMachine.test.ts —
// these tests only verify the IO layer wires syncEvents/commands correctly.

import { describe, expect, it, vi, beforeEach } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { usePhysicalTsumego, stonesToVisionBoard, type PhysicalTsumegoOptions } from './usePhysicalTsumego';
import { API } from '../../api';
import { LedAPI } from '../../api/ledApi';
import type { VisionSyncEvent } from './useVisionSync';
import type { MoveResult, Stone } from '../../hooks/useTsumegoProblem';

vi.mock('../../api', () => ({
  API: {
    visionMonitor: vi.fn().mockResolvedValue(undefined),
    visionPause: vi.fn().mockResolvedValue(undefined),
    visionMoveDetection: vi.fn().mockResolvedValue(undefined),
    visionExpectedBoard: vi.fn().mockResolvedValue(undefined),
    visionSetupMode: vi.fn().mockResolvedValue(undefined),
  },
}));

vi.mock('../../api/ledApi', () => ({
  LedAPI: {
    points: vi.fn().mockResolvedValue({ connected: true }),
    clear: vi.fn().mockResolvedValue({ connected: true }),
  },
}));

// jsdom's HTMLMediaElement.play() logs "Not implemented" noise; the hook's own voice
// wiring is not under test here (useVoice has its own unit coverage), so stub it out.
// IMPORTANT: `speak` must be referentially stable across renders (like the real
// useCallback-memoized useVoice) — created once in the factory closure, not per
// useVoice() call — otherwise usePhysicalTsumego's execute/dispatch memo chain
// never stabilizes and effects that depend on `dispatch` (e.g. the replying-phase
// settle watcher) re-fire on every render, looping forever.
vi.mock('./useVoice', () => {
  const speak = vi.fn();
  return { useVoice: () => ({ speak }) };
});

const BOARD_SIZE = 19;

function makeOpts(overrides: Partial<PhysicalTsumegoOptions> = {}): PhysicalTsumegoOptions {
  return {
    enabled: true,
    visionConnected: true,
    problemKey: 'p1',
    resyncKey: 0,
    boardSize: BOARD_SIZE,
    stones: [],
    isSolved: false,
    showHint: false,
    hintCoords: null,
    isTryMode: false,
    autoAdvance: false,
    syncEvents: [],
    placeStone: vi.fn(),
    undo: vi.fn(),
    playMoveSound: vi.fn(),
    onAdvance: vi.fn(),
    ...overrides,
  };
}

const currentSetupId = () => vi.mocked(API.visionSetupMode).mock.calls.at(-1)?.[1];

const setupProgressEvent = (
  seq: number,
  missing: Array<[number, number]> = [],
  extra: Array<[number, number, number]> = [],
): VisionSyncEvent => ({ seq, type: 'setup_progress', data: { missing, extra, setup_id: currentSetupId() } });

const setupCompleteEvent = (seq: number): VisionSyncEvent => ({ seq, type: 'setup_complete', data: { setup_id: currentSetupId() } });

const moveConfirmedEvent = (seq: number, row: number, col: number, color = 1): VisionSyncEvent => ({
  seq,
  type: 'move_confirmed',
  data: { row, col, color },
});

// Flush the microtasks that follow the mocked (already-resolved) API/LED promises,
// so `.then`/`.catch` continuations settle inside `act` and don't warn.
const flush = () => act(async () => {
  for (let i = 0; i < 40; i++) await Promise.resolve();
});

beforeEach(() => {
  vi.clearAllMocks();
});

describe('usePhysicalTsumego', () => {
  it('consumes every seq-queued event exactly once (no loss, no reprocess)', async () => {
    const stones: Stone[] = [{ player: 'B', coords: [3, 3] }];
    const opts = makeOpts({ stones });
    const { result, rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    expect(result.current.phase).toBe('clearing');

    const progress = setupProgressEvent(0, [], [[5, 5, 1]]);
    const complete = setupCompleteEvent(1);
    const events = [progress, complete];

    rerender({ ...opts, syncEvents: events });
    await flush();

    // Evidence event 1 (setup_progress) was consumed: white-flash "extra" LED command fired
    // (occlusion-proof cue — the LED under the offending stone is hidden, so it blinks bright white).
    expect(LedAPI.points).toHaveBeenCalledWith([{ row: 5, col: 5, color: 'flash' }]);
    // Evidence event 2 (setup_complete) was consumed: phase advanced clearing -> setup,
    // and the physical target now mirrors the screen (non-empty, distinct from the
    // ENABLE-time empty-board setupMode call).
    const expectedTarget = stonesToVisionBoard(stones, BOARD_SIZE);
    expect(API.visionSetupMode).toHaveBeenLastCalledWith(expectedTarget, expect.any(String));
    expect(result.current.phase).toBe('setup');

    const pointsCallsBefore = vi.mocked(LedAPI.points).mock.calls.length;
    const setupModeCallsBefore = vi.mocked(API.visionSetupMode).mock.calls.length;

    // Same two events, new array reference (as a real rerender would produce) — both
    // seqs are <= processedSeqRef, so nothing should be reprocessed.
    rerender({ ...opts, syncEvents: [...events] });
    await flush();

    expect(vi.mocked(LedAPI.points).mock.calls.length).toBe(pointsCallsBefore);
    expect(vi.mocked(API.visionSetupMode).mock.calls.length).toBe(setupModeCallsBefore);
    expect(result.current.phase).toBe('setup');
  });

  it('blinks the white-flash extra LED (~2Hz) and does not spam/reset on identical re-emits', async () => {
    // The 'flash' LED sits under the offending stone (occluded), so it must BLINK. The interval
    // toggles it off (steady-only) then on (steady ∪ flash). Fake timers must be installed BEFORE
    // mount so the blink interval is created against them.
    vi.useFakeTimers();
    try {
      const opts = makeOpts({ stones: [{ player: 'B', coords: [3, 3] }] });
      const { result, rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
        initialProps: opts,
      });
      await act(async () => { await Promise.resolve(); await Promise.resolve(); });
      expect(result.current.phase).toBe('clearing');

      // A stray stone during clearing → white-flash LED, blink phase starts "on".
      rerender({ ...opts, syncEvents: [setupProgressEvent(0, [], [[5, 5, 1]])] });
      await act(async () => { await Promise.resolve(); await Promise.resolve(); });
      expect(LedAPI.points).toHaveBeenLastCalledWith([{ row: 5, col: 5, color: 'flash' }]);

      // One blink tick → flash OFF. Steady set is empty during clearing, so all LEDs go dark.
      vi.mocked(LedAPI.points).mockClear();
      await act(async () => { vi.advanceTimersByTime(450); await Promise.resolve(); });
      expect(LedAPI.points).toHaveBeenLastCalledWith([]);

      // Next tick → flash ON again.
      await act(async () => { vi.advanceTimersByTime(450); await Promise.resolve(); });
      expect(LedAPI.points).toHaveBeenLastCalledWith([{ row: 5, col: 5, color: 'flash' }]);

      // Frame-rate re-emit of the SAME extra (new seq, identical set) must neither re-arm the blink
      // nor re-send: flashKeyRef guards the phase and renderLeds dedups the identical output.
      vi.mocked(LedAPI.points).mockClear();
      rerender({ ...opts, syncEvents: [setupProgressEvent(1, [], [[5, 5, 1]])] });
      await act(async () => { await Promise.resolve(); await Promise.resolve(); });
      expect(LedAPI.points).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  it('wires a physical move_confirmed event into placeStone with converted coords', async () => {
    const opts = makeOpts();
    const placeStone = vi.mocked(opts.placeStone);
    const moveResult: MoveResult = { type: 'correct', sound: 'stone' };
    placeStone.mockReturnValue(moveResult);

    const { result, rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    // clearing -> setup -> ready
    rerender({ ...opts, syncEvents: [setupCompleteEvent(0)] });
    await flush();
    rerender({ ...opts, syncEvents: [setupCompleteEvent(1)] });
    await flush();
    expect(result.current.phase).toBe('ready');

    rerender({ ...opts, syncEvents: [setupCompleteEvent(0), setupCompleteEvent(1), moveConfirmedEvent(2, 10, 4)] });
    await flush();

    // row=10, col=4 -> placeStone(col, boardSize-1-row) = placeStone(4, 8)
    expect(placeStone).toHaveBeenCalledWith(4, 8);
    expect(opts.playMoveSound).toHaveBeenCalledWith('stone');
    expect(result.current.phase).toBe('replying');
  });

  it('pauses recognition and shows the hint LED while showHint is active, gating physical moves in the ready phase', async () => {
    // Isolate the pause gate from the phase gate: reach 'ready' FIRST (unpaused, exactly
    // like the physical-move test), THEN pause. This way the only thing that can stop the
    // move_confirmed from reaching placeStone is the `if (pausedRef.current) continue;`
    // gate — the phase IS 'ready', so the assertion is no longer vacuous.
    const baseOpts = makeOpts();
    const placeStone = vi.mocked(baseOpts.placeStone);
    placeStone.mockReturnValue({ type: 'correct', sound: 'stone' });

    const { result, rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: baseOpts,
    });
    await flush();

    // clearing -> setup -> ready (still unpaused: showHint=false)
    rerender({ ...baseOpts, syncEvents: [setupCompleteEvent(0)] });
    await flush();
    const readyEvents = [setupCompleteEvent(1)];
    rerender({ ...baseOpts, syncEvents: readyEvents });
    await flush();
    expect(result.current.phase).toBe('ready');

    // Now pause via showHint while still in 'ready'.
    const pausedOpts = { ...baseOpts, showHint: true, hintCoords: [7, 11] as [number, number], syncEvents: readyEvents };
    rerender(pausedOpts);
    await flush();

    expect(API.visionPause).toHaveBeenLastCalledWith(true);
    // hintCoords=[x=7,y=11] -> row=boardSize-1-y=18-11=7, col=x=7
    expect(LedAPI.points).toHaveBeenCalledWith([{ row: 7, col: 7, color: 'hint' }]);
    // Phase is genuinely 'ready' — pause is IO-only and does not touch the machine.
    expect(result.current.phase).toBe('ready');

    // Feed a move while paused; the pause gate must swallow it before placeStone.
    rerender({ ...pausedOpts, syncEvents: [...readyEvents, moveConfirmedEvent(2, 3, 3)] });
    await flush();

    expect(placeStone).not.toHaveBeenCalled();
    expect(baseOpts.playMoveSound).not.toHaveBeenCalled();
    expect(result.current.phase).toBe('ready'); // still ready — move never applied
  });

  it('defers ENABLE until the vision WS is connected (no lost SETUP_COMPLETE)', async () => {
    const opts = makeOpts({ visionConnected: false });
    const { result, rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    // WS not open yet → must NOT arm setup-mode (would race the SETUP_COMPLETE and lose it).
    expect(API.visionSetupMode).not.toHaveBeenCalled();
    expect(API.visionMonitor).not.toHaveBeenCalledWith(true);
    expect(result.current.phase).toBe('off');

    // WS opens → ENABLE fires: monitor armed and clearing begins.
    rerender({ ...opts, visionConnected: true });
    await flush();

    expect(API.visionMonitor).toHaveBeenLastCalledWith(true);
    expect(API.visionSetupMode).toHaveBeenCalled();
    expect(result.current.phase).toBe('clearing');
  });

  it('restores initial target when resyncKey bumps (Reset)', async () => {
    const opts = makeOpts();
    const { result, rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    // Drive the machine out of 'clearing' so we can prove Reset brings it back.
    rerender({ ...opts, syncEvents: [setupCompleteEvent(1)] });
    await flush();
    expect(result.current.phase).not.toBe('clearing');

    const monitorCallsBefore = vi.mocked(API.visionMonitor).mock.calls.length;
    const setupCallsBefore = vi.mocked(API.visionSetupMode).mock.calls.length;

    // Reset bumps resyncKey → lifecycle restarts: monitor re-armed + machine re-clears.
    rerender({ ...opts, resyncKey: 1 });
    await flush();

    expect(result.current.phase).toBe('restoring');
    expect(vi.mocked(API.visionMonitor).mock.calls.length).toBeGreaterThan(monitorCallsBefore);
    expect(API.visionMonitor).toHaveBeenLastCalledWith(true);
    expect(vi.mocked(API.visionSetupMode).mock.calls.length).toBeGreaterThan(setupCallsBefore);
  });

  it('reset synchronously blocks moves, rejects stale targets, and guides extras and missing colors', async () => {
    const opts = makeOpts();
    const { result, rerender } = renderHook(usePhysicalTsumego, { initialProps: opts });
    await flush();
    rerender({ ...opts, syncEvents: [setupCompleteEvent(0)] });
    await flush();
    rerender({ ...opts, syncEvents: [setupCompleteEvent(1)] });
    await flush();
    expect(result.current.canAcceptInput()).toBe(true);
    const staleId = currentSetupId();
    const board = stonesToVisionBoard([{ player: 'B', coords: [3, 3] }, { player: 'W', coords: [4, 4] }], 19);
    act(() => {
      result.current.resetToInitial(board);
      expect(result.current.canAcceptInput()).toBe(false);
      result.current.onScreenMove({ type: 'incorrect' }, []);
    });
    await flush();
    const resetId = currentSetupId();
    expect(resetId).not.toBe(staleId);
    expect(API.visionSetupMode).toHaveBeenLastCalledWith(board, resetId);
    rerender({ ...opts, syncEvents: [
      { seq: 2, type: 'setup_complete', data: { setup_id: staleId } },
      { seq: 3, type: 'setup_progress', data: { setup_id: staleId, missing: [], extra: [[1, 1, 1]] } },
      moveConfirmedEvent(4, 2, 2),
      setupProgressEvent(5, [[15, 3], [14, 4]], [[6, 6, 2]]),
    ] });
    await flush();
    expect(result.current.phase).toBe('restoring');
    expect(opts.placeStone).not.toHaveBeenCalled();
    expect(opts.undo).not.toHaveBeenCalled();
    expect(LedAPI.points).toHaveBeenLastCalledWith([
      { row: 15, col: 3, color: 'black' }, { row: 14, col: 4, color: 'white' }, { row: 6, col: 6, color: 'flash' },
    ]);
    rerender({ ...opts, syncEvents: [setupCompleteEvent(6)] });
    await flush();
    expect(result.current.phase).toBe('ready');
    expect(API.visionExpectedBoard).toHaveBeenLastCalledWith(board);
    expect(API.visionMoveDetection).toHaveBeenLastCalledWith(true);
    rerender({ ...opts, physicalRequested: true, enabled: false });
    await flush();
    rerender({ ...opts, physicalRequested: true });
    await flush();
    expect(result.current.phase).toBe('clearing'); // completed reset intent is no longer pending
  });

  it.each(['connection', 'readiness'] as const)('preserves reset intent during %s outage, but clears it on explicit off and problem change', async (outage) => {
    const opts = makeOpts({ physicalRequested: true });
    const { result, rerender } = renderHook(usePhysicalTsumego, { initialProps: opts });
    await flush();
    const board = stonesToVisionBoard([{ player: 'B', coords: [2, 2] }], 19);
    act(() => result.current.resetToInitial(board));
    await flush();
    rerender({ ...opts, ...(outage === 'connection' ? { visionConnected: false } : { enabled: false }) });
    await flush();
    expect(result.current.hasPendingReset()).toBe(true);
    rerender(opts);
    await flush();
    expect(result.current.phase).toBe('restoring');
    expect(API.visionSetupMode).toHaveBeenLastCalledWith(board, expect.any(String));
    rerender({ ...opts, enabled: false, physicalRequested: false });
    await flush();
    expect(result.current.hasPendingReset()).toBe(false);
    rerender(opts);
    await flush();
    expect(result.current.phase).toBe('clearing');
    act(() => result.current.resetToInitial(board));
    await flush();
    rerender({ ...opts, problemKey: 'p2' });
    await flush();
    expect(result.current.phase).toBe('clearing');
  });

  it('allows screen exploration in ready try mode while physical recognition stays paused, and reset fences the old try render', async () => {
    const opts = makeOpts();
    const { result, rerender } = renderHook(usePhysicalTsumego, { initialProps: opts });
    await flush();
    rerender({ ...opts, syncEvents: [setupCompleteEvent(0)] });
    await flush();
    rerender({ ...opts, syncEvents: [setupCompleteEvent(1)] });
    await flush();
    const tryOpts = { ...opts, isTryMode: true };
    rerender(tryOpts);
    await flush();
    expect(result.current.phase).toBe('ready');
    expect(result.current.canAcceptInput()).toBe(true);
    rerender({ ...tryOpts, syncEvents: [moveConfirmedEvent(2, 4, 4)] });
    await flush();
    expect(opts.placeStone).not.toHaveBeenCalled();
    expect(API.visionPause).toHaveBeenLastCalledWith(true);
    act(() => {
      result.current.resetToInitial(stonesToVisionBoard([], 19));
      expect(result.current.canAcceptInput()).toBe(false);
    });
    await flush();
    // Hook has re-rendered with the old isTryMode=true props; reset still wins.
    expect(result.current.phase).toBe('restoring');
    expect(result.current.canAcceptInput()).toBe(false);
  });

  it('serializes an in-flight old setup before the newest reset, dropping queued stale commands', async () => {
    let finishOld!: () => void;
    vi.mocked(API.visionSetupMode).mockImplementationOnce(() => new Promise<void>((resolve) => { finishOld = resolve; }));
    const opts = makeOpts();
    const { result } = renderHook(usePhysicalTsumego, { initialProps: opts });
    await flush();
    const first = stonesToVisionBoard([{ player: 'B', coords: [1, 1] }], 19);
    const newest = stonesToVisionBoard([{ player: 'W', coords: [5, 5] }], 19);
    act(() => { result.current.resetToInitial(first); result.current.resetToInitial(newest); });
    await flush();
    expect(API.visionSetupMode).toHaveBeenCalledTimes(1);
    await act(async () => { finishOld(); });
    await flush();
    expect(API.visionSetupMode).toHaveBeenCalledTimes(2);
    expect(API.visionSetupMode).toHaveBeenLastCalledWith(newest, expect.any(String));
  });

  it('reset aborts solved celebration and try-exit cannot replace the initial target', async () => {
    vi.useFakeTimers();
    try {
      const opts = makeOpts({ autoAdvance: true });
      const { result, rerender } = renderHook(usePhysicalTsumego, { initialProps: opts });
      await flush();
      rerender({ ...opts, isSolved: true });
      await flush();
      expect(result.current.phase).toBe('solved');
      rerender({ ...opts, isTryMode: true });
      await flush();
      const board = stonesToVisionBoard([{ player: 'B', coords: [7, 7] }], 19);
      act(() => result.current.resetToInitial(board));
      rerender({ ...opts, isTryMode: false });
      await flush();
      await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
      expect(result.current.phase).toBe('restoring');
      expect(API.visionSetupMode).toHaveBeenLastCalledWith(board, expect.any(String));
      expect(opts.onAdvance).not.toHaveBeenCalled();
    } finally { vi.useRealTimers(); }
  });

  it('tears down vision/LED state on unmount', async () => {
    const opts = makeOpts();
    const { unmount } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    const monitorCallsBefore = vi.mocked(API.visionMonitor).mock.calls.length;
    const pauseCallsBefore = vi.mocked(API.visionPause).mock.calls.length;
    const moveDetCallsBefore = vi.mocked(API.visionMoveDetection).mock.calls.length;
    const ledClearCallsBefore = vi.mocked(LedAPI.clear).mock.calls.length;

    await act(async () => {
      unmount();
      await Promise.resolve();
    });

    expect(vi.mocked(API.visionMonitor).mock.calls.length).toBeGreaterThan(monitorCallsBefore);
    expect(vi.mocked(API.visionPause).mock.calls.length).toBeGreaterThan(pauseCallsBefore);
    expect(vi.mocked(API.visionMoveDetection).mock.calls.length).toBeGreaterThan(moveDetCallsBefore);
    expect(vi.mocked(LedAPI.clear).mock.calls.length).toBeGreaterThan(ledClearCallsBefore);

    expect(API.visionMonitor).toHaveBeenLastCalledWith(false);
    expect(API.visionPause).toHaveBeenLastCalledWith(false);
    expect(API.visionMoveDetection).toHaveBeenLastCalledWith(false);
  });

  it('lights flash LED immediately on physical wrong move_confirmed and AI reply BOARD_SETTLED before setup_progress arrives (while screen wrong move does not flash)', async () => {
    const opts = makeOpts();
    const placeStone = vi.mocked(opts.placeStone);
    const { result, rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    // clearing -> setup -> ready
    rerender({ ...opts, syncEvents: [setupCompleteEvent(0)] });
    await flush();
    rerender({ ...opts, syncEvents: [setupCompleteEvent(1)] });
    await flush();
    expect(result.current.phase).toBe('ready');

    // 1. Screen-click wrong move must NOT emit a physical flash LED
    vi.mocked(LedAPI.points).mockClear();
    const preBoard = stonesToVisionBoard(opts.stones, BOARD_SIZE);
    act(() => {
      result.current.onScreenMove({ type: 'incorrect' }, preBoard);
    });
    expect(result.current.phase).toBe('removing');
    expect(LedAPI.points).not.toHaveBeenCalled();
    await flush();

    // Converge back to ready
    rerender({ ...opts, syncEvents: [setupCompleteEvent(0), setupCompleteEvent(1), setupCompleteEvent(2)] });
    await flush();
    expect(result.current.phase).toBe('ready');

    // 2. Physical wrong move_confirmed emits flash LED synchronously before any setup_progress!
    vi.mocked(LedAPI.points).mockClear();
    placeStone.mockReturnValueOnce({ type: 'incorrect', sound: 'incorrect' });
    rerender({
      ...opts,
      syncEvents: [setupCompleteEvent(0), setupCompleteEvent(1), setupCompleteEvent(2), moveConfirmedEvent(3, 6, 7)],
    });
    expect(result.current.phase).toBe('removing');
    expect(LedAPI.points).toHaveBeenCalledTimes(1);
    expect(LedAPI.points).toHaveBeenCalledWith([{ row: 6, col: 7, color: 'flash' }]);
    await flush();

    // Converge back to ready
    rerender({
      ...opts,
      syncEvents: [
        setupCompleteEvent(0),
        setupCompleteEvent(1),
        setupCompleteEvent(2),
        moveConfirmedEvent(3, 6, 7),
        setupCompleteEvent(4),
      ],
    });
    await flush();
    expect(result.current.phase).toBe('ready');

    // 3. Physical correct move with scheduledReply -> BOARD_SETTLED lights AI reply LED immediately before setup_progress!
    vi.mocked(LedAPI.points).mockClear();
    placeStone.mockReturnValueOnce({
      type: 'correct',
      sound: 'stone',
      scheduledReply: { player: 'W', coords: [3, 14] },
    });
    rerender({
      ...opts,
      syncEvents: [
        setupCompleteEvent(0),
        setupCompleteEvent(1),
        setupCompleteEvent(2),
        moveConfirmedEvent(3, 6, 7),
        setupCompleteEvent(4),
        moveConfirmedEvent(5, 5, 5),
      ],
    });
    await flush();
    expect(result.current.phase).toBe('replying');
    expect(LedAPI.points).not.toHaveBeenCalled();

    // Screen settles with AI reply at [x=3, y=14] -> vision row = 19 - 1 - 14 = 4, col = 3
    rerender({
      ...opts,
      stones: [
        { player: 'B', coords: [5, 13] },
        { player: 'W', coords: [3, 14] },
      ],
      syncEvents: [
        setupCompleteEvent(0),
        setupCompleteEvent(1),
        setupCompleteEvent(2),
        moveConfirmedEvent(3, 6, 7),
        setupCompleteEvent(4),
        moveConfirmedEvent(5, 5, 5),
      ],
    });
    expect(LedAPI.points).toHaveBeenCalledTimes(1);
    expect(LedAPI.points).toHaveBeenCalledWith([{ row: 4, col: 3, color: 'white' }]);
    await flush();
  });

  it('serializes delayed flash interval LED calls behind/against LedAPI.clear and skips stale queued flash ticks within the same runId', async () => {
    vi.useFakeTimers();
    try {
      const opts = makeOpts();
      const placeStone = vi.mocked(opts.placeStone);
      const { result, rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
        initialProps: opts,
      });
      await flush();

      // clearing -> setup -> ready
      rerender({ ...opts, syncEvents: [setupCompleteEvent(0)] });
      await flush();
      rerender({ ...opts, syncEvents: [setupCompleteEvent(1)] });
      await flush();

      // Enter removing with physical wrong move at [5, 5] -> flash LED immediately on
      placeStone.mockReturnValueOnce({ type: 'incorrect', sound: 'incorrect' });
      rerender({
        ...opts,
        syncEvents: [setupCompleteEvent(0), setupCompleteEvent(1), moveConfirmedEvent(2, 5, 5)],
      });
      await flush();
      expect(result.current.phase).toBe('removing');

      // Make the next 450ms flash tick slow/pending!
      let resolveSlowTick!: (v: { connected: boolean }) => void;
      vi.mocked(LedAPI.points).mockClear();
      vi.mocked(LedAPI.clear).mockClear();
      vi.mocked(LedAPI.points).mockImplementationOnce(
        () => new Promise((resolve) => { resolveSlowTick = resolve; }),
      );

      // Tick 1 (450ms): toggles flash OFF -> calls LedAPI.points([]) synchronously (idle -> 0 extra microtasks), now in flight!
      act(() => {
        vi.advanceTimersByTime(450);
      });
      expect(LedAPI.points).toHaveBeenCalledTimes(1);
      expect(LedAPI.points).toHaveBeenLastCalledWith([]);

      // Tick 2 (another 450ms while Tick 1 is STILL in flight): must queue, NOT overtake Tick 1
      act(() => {
        vi.advanceTimersByTime(450);
      });
      expect(LedAPI.points).toHaveBeenCalledTimes(1);

      // Now setup_complete arrives (removing -> ready) within the SAME runId while Tick 1 is still in flight!
      // ledClear() must wait for Tick 1, skip stale Tick 2, and THEN call LedAPI.clear() once.
      rerender({
        ...opts,
        syncEvents: [setupCompleteEvent(0), setupCompleteEvent(1), moveConfirmedEvent(2, 5, 5), setupCompleteEvent(3)],
      });
      expect(result.current.phase).toBe('ready');
      expect(LedAPI.clear).not.toHaveBeenCalled();

      // Finish slow Tick 1 -> stale Tick 2 must be skipped, LedAPI.clear runs!
      await act(async () => {
        resolveSlowTick({ connected: true });
        await Promise.resolve();
      });
      await flush();

      expect(LedAPI.points).toHaveBeenCalledTimes(1); // Tick 2 never fired!
      expect(LedAPI.clear).toHaveBeenCalledTimes(1);

      // Verify lastLedKeyRef wasn't corrupted: another wrong move at [5, 5] still fires LedAPI.points([{5,5,'flash'}])!
      vi.mocked(LedAPI.points).mockClear();
      placeStone.mockReturnValueOnce({ type: 'incorrect', sound: 'incorrect' });
      rerender({
        ...opts,
        syncEvents: [
          setupCompleteEvent(0),
          setupCompleteEvent(1),
          moveConfirmedEvent(2, 5, 5),
          setupCompleteEvent(3),
          moveConfirmedEvent(4, 5, 5),
        ],
      });
      expect(LedAPI.points).toHaveBeenCalledTimes(1);
      expect(LedAPI.points).toHaveBeenCalledWith([{ row: 5, col: 5, color: 'flash' }]);
      await flush();
    } finally {
      vi.useRealTimers();
    }
  });

  it('serializes unmount LedAPI.clear() behind an in-flight LedAPI.points call', async () => {
    vi.useFakeTimers();
    try {
      const opts = makeOpts();
      const { rerender, unmount } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
        initialProps: opts,
      });
      await flush();

      let resolveSlow!: (v: { connected: boolean }) => void;
      vi.mocked(LedAPI.points).mockImplementationOnce(
        () => new Promise((resolve) => { resolveSlow = resolve; }),
      );
      vi.mocked(LedAPI.clear).mockClear();

      rerender({ ...opts, syncEvents: [setupProgressEvent(0, [], [[4, 4, 1]])] });
      expect(LedAPI.points).toHaveBeenCalledTimes(1);

      // Unmount while LedAPI.points is still in flight -> clear must wait, then still execute!
      act(() => {
        unmount();
      });
      expect(LedAPI.clear).not.toHaveBeenCalled();

      await act(async () => {
        resolveSlow({ connected: true });
      });
      await flush();

      expect(LedAPI.clear).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('supersedes stale cleanup LedAPI.clear() when problemKey switches to a new run in the same commit', async () => {
    const opts = makeOpts();
    const { rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    let resolveSlow!: (v: { connected: boolean }) => void;
    vi.mocked(LedAPI.points).mockImplementationOnce(
      () => new Promise((resolve) => { resolveSlow = resolve; }),
    );
    vi.mocked(LedAPI.clear).mockClear();

    rerender({ ...opts, syncEvents: [setupProgressEvent(0, [], [[4, 4, 1]])] });
    expect(LedAPI.points).toHaveBeenCalledTimes(1);

    // Switch problemKey while LedAPI.points is still in flight:
    // cleanup's clear is queued with cleanupLedGen, then new run's ENABLE bumps ledGenRef
    // so only the new run's LedAPI.clear executes once!
    rerender({ ...opts, problemKey: 'p2', syncEvents: [setupProgressEvent(0, [], [[4, 4, 1]])] });
    expect(LedAPI.clear).not.toHaveBeenCalled();

    await act(async () => {
      resolveSlow({ connected: true });
    });
    await flush();

    expect(LedAPI.clear).toHaveBeenCalledTimes(1);
  });

  it('consumes vision events synchronously via subscribeVisionEvents without needing syncEvents prop updates', async () => {
    const listeners = new Set<(event: VisionSyncEvent) => void>();
    const subscribe = (fn: (event: VisionSyncEvent) => void) => {
      listeners.add(fn);
      return () => { listeners.delete(fn); };
    };
    const emit = (e: VisionSyncEvent) => {
      for (const fn of Array.from(listeners)) fn(e);
    };

    const placeStone = vi.fn().mockReturnValue({ type: 'correct', sound: 'stone' });
    const playMoveSound = vi.fn();
    const opts = makeOpts({ subscribeVisionEvents: subscribe, placeStone, playMoveSound });
    const { result } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    act(() => emit(setupCompleteEvent(0)));
    await flush();
    act(() => emit(setupCompleteEvent(1)));
    await flush();
    expect(result.current.phase).toBe('ready');

    act(() => emit(moveConfirmedEvent(2, 4, 5, 1)));
    expect(placeStone).toHaveBeenCalledWith(5, BOARD_SIZE - 1 - 4);
    expect(playMoveSound).toHaveBeenCalledWith('stone');
  });

  it('skips redundant mount visionPause/ledClear and hint LedAPI.clear before LedAPI.points', async () => {
    const opts = makeOpts();
    const { rerender } = renderHook((props: PhysicalTsumegoOptions) => usePhysicalTsumego(props), {
      initialProps: opts,
    });
    await flush();

    // Unpaused initial mount must NOT call visionPause(false) or a second ledClear after ENABLE's ledClear.
    expect(API.visionPause).not.toHaveBeenCalled();
    expect(LedAPI.clear).toHaveBeenCalledTimes(1);

    vi.mocked(LedAPI.clear).mockClear();
    vi.mocked(LedAPI.points).mockClear();

    // Show hint -> directly emits LedAPI.points without redundant LedAPI.clear first!
    rerender({ ...opts, showHint: true, hintCoords: [7, 11] });
    await flush();
    expect(API.visionPause).toHaveBeenLastCalledWith(true);
    expect(LedAPI.clear).not.toHaveBeenCalled();
    expect(LedAPI.points).toHaveBeenLastCalledWith([{ row: BOARD_SIZE - 1 - 11, col: 7, color: 'hint' }]);

    // Exit hint -> calls ledClear once & visionPause(false)
    rerender({ ...opts, showHint: false, hintCoords: [7, 11] });
    await flush();
    expect(API.visionPause).toHaveBeenLastCalledWith(false);
    expect(LedAPI.clear).toHaveBeenCalledTimes(1);
  });
});
