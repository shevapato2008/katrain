import { act, renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useVisionSync, type VisionSyncEvent } from './useVisionSync';
import type { BaipuStep } from '../../api/baipuApi';
import { REPORT_HINT_LED_COLORS } from '../../api/ledApi';
const calls: string[] = [];
const slow = (ms: number) => new Promise(r => setTimeout(r, ms));
const { setup, detected, arm, monitor, pause, visionBind, visionUnbind } = vi.hoisted(() => ({
  setup: vi.fn(), detected: vi.fn(), arm: vi.fn(), monitor: vi.fn(), pause: vi.fn(),
  visionBind: vi.fn(), visionUnbind: vi.fn(),
}));
vi.mock('../../api', () => ({ API: {
  visionMonitor: monitor, visionSetupMode: setup, visionMoveDetection: arm,
  visionExpectedBoard: vi.fn(async () => { calls.push('expected'); }),
  visionPause: pause, visionDetectedBoard: detected,
  visionBind, visionUnbind,
} }));
const { ledPoints, ledClear } = vi.hoisted(() => ({ ledPoints: vi.fn(), ledClear: vi.fn() }));
vi.mock('../../api/ledApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/ledApi')>();
  return { ...actual, LedAPI: { points: ledPoints, clear: ledClear } };
});
import { API } from '../../api';
import { usePhysicalBaipu, type PhysicalBaipuOptions } from './usePhysicalBaipu';
const empty = () => Array.from({ length: 3 }, () => Array(3).fill(0));
const step: BaipuStep = { kind: 'move', move_index: 0, property: 'B', row: 1, col: 1, color: 'B', removed: [], board_hash: 'h' };
const ev = (seq: number, type: string, data: Record<string, unknown> = {}) => ({ seq, type, data }) as VisionSyncEvent;
const settle = () => act(async () => { await slow(40); });
const setupId = () => setup.mock.calls.at(-1)![1] as string;
const base = (): PhysicalBaipuOptions => ({ enabled: true, visionConnected: true, syncEvents: [], identity: 'u1:g1', k: 0,
  board: empty(), step, next: { row: 1, col: 1, color: 1 }, paused: false, hintLeds: [], onMatched: vi.fn() });
beforeEach(() => {
  vi.clearAllMocks(); calls.length = 0; vi.useRealTimers();
  setup.mockImplementation(async () => { await slow(5); calls.push('setup'); });
  arm.mockImplementation(async () => { calls.push('arm'); });
  monitor.mockImplementation(async () => { calls.push('monitor'); });
  pause.mockImplementation(async () => { calls.push('pause'); });
  visionBind.mockResolvedValue(undefined);
  visionUnbind.mockResolvedValue(undefined);
  ledPoints.mockResolvedValue({ connected: true }); ledClear.mockResolvedValue({ connected: true });
});
describe('physical transaction IO', () => {
  it('waits for websocket and serializes clear before setup with a fresh ID', async () => {
    const opts = base();
    const { rerender } = renderHook(p => usePhysicalBaipu(p), { initialProps: { ...opts, visionConnected: false } });
    await settle(); expect(calls).toEqual([]);
    let finish!: (v: { connected: boolean }) => void;
    ledClear.mockImplementationOnce(() => new Promise(r => { finish = r; }));
    rerender(opts); await settle(); expect(calls).toEqual(['monitor', 'arm']);
    await act(async () => { finish({ connected: true }); }); await settle();
    expect(calls).toEqual(['monitor', 'arm', 'setup']);
    expect(setupId()).toContain(':0:entry:');
  });
  it('ignores stale setup completion and commits a placement only once', async () => {
    const opts = base(); const { rerender, result } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle(); const id = setupId();
    rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: 'old' })] }); await settle();
    expect(result.current.phase).toBe('setup');
    rerender({ ...opts, syncEvents: [ev(1, 'setup_complete', { setup_id: id }), ev(2, 'move_confirmed', { row: 1, col: 1, color: 1 }), ev(3, 'move_confirmed', { row: 1, col: 1, color: 1 })] });
    await settle(); expect(opts.onMatched).toHaveBeenCalledTimes(1);
  });
  it('final self-removal keeps k uncommitted until its new setup target is confirmed', async () => {
    const opts = { ...base(), step: { ...step, removed: [{ row: 1, col: 1 }] } };
    const { rerender, result } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle(); const entryId = setupId();
    rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: entryId }), ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 })] });
    await settle(); expect(result.current.stage).toBe('post'); expect(opts.onMatched).not.toHaveBeenCalled();
    const postId = setupId(); expect(postId).not.toBe(entryId);
    rerender({ ...opts, syncEvents: [ev(2, 'setup_complete', { setup_id: entryId })] }); await settle();
    expect(opts.onMatched).not.toHaveBeenCalled();
    rerender({ ...opts, syncEvents: [ev(3, 'setup_complete', { setup_id: postId })] }); await settle();
    expect(opts.onMatched).toHaveBeenCalledTimes(1);
  });
  it('rechecks authoritative target without reading or adopting the observed board', async () => {
    const opts = base(); const { result } = renderHook(() => usePhysicalBaipu(opts)); await settle();
    const id = setupId(); act(() => result.current.recheck()); await settle();
    expect(setup.mock.calls.at(-1)![0]).toEqual(opts.board); expect(setupId()).not.toBe(id);
    expect(detected).not.toHaveBeenCalled();
  });
  it('pause cancels pending completion and resume establishes entry before unpausing', async () => {
    const opts = base(); const { rerender } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle(); const id = setupId();
    rerender({ ...opts, paused: true, syncEvents: [ev(0, 'setup_complete', { setup_id: id }), ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 })] });
    await settle(); expect(opts.onMatched).not.toHaveBeenCalled(); calls.length = 0;
    rerender(opts); await settle(); expect(calls).toEqual(['arm', 'setup', 'pause']);
    expect(setupId()).not.toBe(id);
  });
  it('identity change and unmount disarm, unpause, stop monitor and clear lights', async () => {
    const opts = base(); const { rerender, unmount } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle(); const id = setupId(); rerender({ ...opts, identity: 'u2:g1' }); await settle();
    expect(setupId()).not.toBe(id); calls.length = 0; unmount(); await settle();
    expect(calls).toEqual(['arm', 'pause', 'monitor']); expect(ledClear).toHaveBeenCalled();
  });
  it('simultaneous cursor change and unpause dispatches setupMode and unpauses without aborting setup', async () => {
    const opts = { ...base(), paused: true };
    const { rerender } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle(); const pausedId = setupId(); calls.length = 0;
    const nextStep: BaipuStep = { ...step, move_index: 1, row: 0, col: 0, color: 'W', property: 'W' };
    rerender({ ...base(), k: 1, step: nextStep, next: { row: 0, col: 0, color: 2 }, paused: false });
    await settle();
    expect(calls).toEqual(['arm', 'setup', 'pause']);
    expect(setupId()).not.toBe(pausedId);
  });
  it('hintBlink: false emits steady rainbow LEDs when paused and restores setupMode + pause(false) on unpause', async () => {
    const opts = base();
    const { rerender } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle();
    const firstId = setupId();
    const rainbow = REPORT_HINT_LED_COLORS.map((color, idx) => ({ row: Math.floor(idx / 3), col: idx % 3, color }));
    ledPoints.mockClear(); ledClear.mockClear(); setup.mockClear(); pause.mockClear(); calls.length = 0;

    rerender({ ...opts, paused: true, hintLeds: rainbow, hintBlink: false });
    await settle();
    expect(pause).toHaveBeenLastCalledWith(true);
    expect(ledPoints).toHaveBeenCalledWith(rainbow);
    expect(ledClear).not.toHaveBeenCalled();
    // Steady LEDs should not blink off over the blink interval.
    await act(async () => { await slow(500); });
    expect(ledClear).not.toHaveBeenCalled();

    calls.length = 0; ledPoints.mockClear();
    rerender({ ...opts, paused: false, hintLeds: [], hintBlink: false });
    await settle();
    expect(calls).toEqual(['arm', 'setup', 'pause']);
    expect(pause).toHaveBeenLastCalledWith(false);
    expect(setupId()).not.toBe(firstId);
  });
  it('advancing k -> k+1 into isDone fires onMatched only once and skips setupMode', async () => {
    const opts = base();
    const { rerender, result } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle();
    const id = setupId();
    setup.mockClear(); ledClear.mockClear();

    rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: id }), ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 })] });
    await settle();
    expect(opts.onMatched).toHaveBeenCalledTimes(1);

    const doneBoard = empty();
    doneBoard[1][1] = 1;
    rerender({ ...opts, k: 1, board: doneBoard, step: undefined, next: null, paused: true, hintLeds: [], hintBlink: false });
    await settle();
    expect(opts.onMatched).toHaveBeenCalledTimes(1);
    expect(setup).not.toHaveBeenCalled();
    expect(result.current.phase).toBe('paused');
    expect(pause).toHaveBeenLastCalledWith(true);
    expect(ledClear).toHaveBeenCalled();
  });
  it('toggling hintLeds at isDone updates LEDs cleanly, and stepping back k+1 -> k unpauses and runs setupMode', async () => {
    const doneBoard = empty();
    doneBoard[1][1] = 1;
    const opts: PhysicalBaipuOptions = {
      ...base(), k: 1, board: doneBoard, step: undefined, next: null, paused: true, hintLeds: [], hintBlink: false,
    };
    const { rerender, result } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle();
    expect(setup).not.toHaveBeenCalled();
    expect(result.current.phase).toBe('paused');
    expect(pause).toHaveBeenLastCalledWith(true);

    const rainbow = [
      { row: 0, col: 0, color: 'red' as const },
      { row: 0, col: 1, color: 'hint_orange' as const },
    ];
    ledPoints.mockClear(); ledClear.mockClear();
    rerender({ ...opts, hintLeds: rainbow });
    await settle();
    expect(ledPoints).toHaveBeenCalledWith(rainbow);
    expect(ledClear).not.toHaveBeenCalled();

    ledPoints.mockClear(); ledClear.mockClear();
    rerender({ ...opts, hintLeds: [] });
    await settle();
    expect(ledClear).toHaveBeenCalled();

    setup.mockClear(); pause.mockClear(); calls.length = 0;
    rerender({ ...base(), k: 0, paused: false, hintLeds: [], hintBlink: false });
    await settle();
    expect(pause).toHaveBeenLastCalledWith(false);
    expect(setup).toHaveBeenCalledTimes(1);
    expect(setup.mock.calls[0][0]).toEqual(empty());
    expect(setupId()).toContain(':0:entry:');
    expect(result.current.reason).toBe('undo');
    expect(result.current.phase).toBe('setup');
  });
  it('useVisionSync(null, undefined, undefined, false) opens zero WebSockets and schedules zero timers', () => {
    vi.useFakeTimers();
    const WsSpy = vi.fn();
    vi.stubGlobal('WebSocket', WsSpy);
    const setTimeoutSpy = vi.spyOn(globalThis, 'setTimeout');
    try {
      const { result, unmount } = renderHook(() => useVisionSync(null, undefined, undefined, false));
      expect(WsSpy).not.toHaveBeenCalled();
      expect(setTimeoutSpy).not.toHaveBeenCalled();
      expect(vi.getTimerCount()).toBe(0);
      expect(visionBind).not.toHaveBeenCalled();
      expect(visionUnbind).not.toHaveBeenCalled();
      expect(result.current.connected).toBe(false);
      expect(result.current.bindState).toBe('idle');
      unmount();
      expect(visionUnbind).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
      vi.restoreAllMocks();
    }
  });
  it('coalesces awaitPlacement into parallel visionMonitorStep + setLeds and avoids OFF flicker on finish', async () => {
    let finishStep!: () => void;
    const monitorStep = vi.fn().mockImplementation(
      () => new Promise<void>((r) => { finishStep = r; }),
    );
    (API as Record<string, unknown>).visionMonitorStep = monitorStep;
    try {
      const step0: BaipuStep = { kind: 'move', move_index: 0, property: 'B', row: 1, col: 1, color: 'B', removed: [], board_hash: 'h0' };
      const step1: BaipuStep = { kind: 'move', move_index: 1, property: 'W', row: 0, col: 2, color: 'W', removed: [], board_hash: 'h1' };
      const board1 = empty();
      board1[1][1] = 1;
      const onMatched = vi.fn();
      const opts0: PhysicalBaipuOptions = {
        ...base(), k: 0, board: empty(), step: step0, next: { row: 1, col: 1, color: 1 }, onMatched,
      };
      const { rerender } = renderHook((p) => usePhysicalBaipu(p), { initialProps: opts0 });
      await settle();
      const id = setupId();

      // Complete entry setup -> coalesces into monitorStep + ledPoints (no visionMoveDetection / visionExpectedBoard)
      arm.mockClear();
      (API.visionExpectedBoard as ReturnType<typeof vi.fn>).mockClear();
      ledPoints.mockClear();
      ledClear.mockClear();
      rerender({ ...opts0, syncEvents: [ev(0, 'setup_complete', { setup_id: id })] });
      await act(async () => { await slow(10); });

      expect(monitorStep).toHaveBeenCalledTimes(1);
      expect(monitorStep).toHaveBeenLastCalledWith({ armed: true, expected_board: empty() });
      // Parallel: LedAPI.points already fired before monitorStep resolved!
      expect(ledPoints).toHaveBeenCalledWith([{ row: 1, col: 1, color: 'black' }]);
      expect(arm).not.toHaveBeenCalled();
      expect(API.visionExpectedBoard).not.toHaveBeenCalled();

      await act(async () => { finishStep(); });
      await settle();

      // Confirm move 0 -> finish emits matched() without LedAPI.clear() or visionMoveDetection(false)
      ledClear.mockClear();
      ledPoints.mockClear();
      monitorStep.mockClear().mockResolvedValue(undefined);
      rerender({ ...opts0, syncEvents: [ev(0, 'setup_complete', { setup_id: id }), ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 })] });
      await act(async () => { await slow(10); });
      expect(onMatched).toHaveBeenCalledTimes(1);

      // Cursor advances k: 0 -> 1 (verified): coalesced monitorStep + direct ledPoints transition without intermediate ledClear
      rerender({ ...opts0, k: 1, board: board1, step: step1, next: { row: 0, col: 2, color: 2 }, syncEvents: [ev(0, 'setup_complete', { setup_id: id }), ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 })] });
      await settle();
      expect(monitorStep).toHaveBeenLastCalledWith({ armed: true, expected_board: board1 });
      expect(ledPoints).toHaveBeenCalledWith([{ row: 0, col: 2, color: 'white' }]);
      expect(ledClear).not.toHaveBeenCalled();
      expect(arm).not.toHaveBeenCalled();
    } finally {
      delete (API as Record<string, unknown>).visionMonitorStep;
    }
  });
  it('handles ambiguous_stone on s.next by clearing glare immediately and relighting after 3000ms', async () => {
    vi.useFakeTimers();
    const opts = base();
    const { rerender } = renderHook((p) => usePhysicalBaipu(p), { initialProps: opts });
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    const id = setupId();

    rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: id })] });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(ledPoints).toHaveBeenLastCalledWith([{ row: 1, col: 1, color: 'black' }]);

    ledClear.mockClear();
    ledPoints.mockClear();
    // Other intersection is ignored
    rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: id }), ev(1, 'ambiguous_stone', { row: 2, col: 2, color: 2 })] });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(ledClear).not.toHaveBeenCalled();

    // s.next intersection clears glare immediately and relights after 3000ms
    rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: id }), ev(1, 'ambiguous_stone', { row: 2, col: 2, color: 2 }), ev(2, 'ambiguous_stone', { row: 1, col: 1, color: 2 })] });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(ledClear).toHaveBeenCalledTimes(1);
    expect(ledPoints).not.toHaveBeenCalled();

    await act(async () => { await vi.advanceTimersByTimeAsync(3000); });
    expect(ledPoints).toHaveBeenLastCalledWith([{ row: 1, col: 1, color: 'black' }]);
  });
  it('serializes BLINK_MS ticks behind slow LedAPI calls and aborts stale blink ticks on transition', async () => {
    vi.useFakeTimers();
    const opts = base();
    const { rerender } = renderHook((p) => usePhysicalBaipu(p), { initialProps: opts });
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    const id = setupId();

    let finishFirstBlink!: (v: { connected: boolean }) => void;
    ledPoints.mockImplementationOnce(() => new Promise((r) => { finishFirstBlink = r; }));
    ledPoints.mockClear();
    ledClear.mockClear();

    // Trigger setup_progress with an extra stone (starts slow LedAPI.points and BLINK_MS interval)
    rerender({ ...opts, syncEvents: [ev(0, 'setup_progress', { setup_id: id, missing: [], extra: [[0, 0, 2]] })] });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(ledPoints).toHaveBeenCalledTimes(1);
    expect(ledClear).not.toHaveBeenCalled();

    // Advance past BLINK_MS (450ms) while first LedAPI.points is still unresolved -> blink tick is queued behind it
    await act(async () => { await vi.advanceTimersByTimeAsync(460); });
    expect(ledClear).not.toHaveBeenCalled();

    // Now setup completes before the slow LedAPI.points finishes -> transitions to await ([1,1])
    ledPoints.mockResolvedValue({ connected: true });
    rerender({ ...opts, syncEvents: [ev(0, 'setup_progress', { setup_id: id, missing: [], extra: [[0, 0, 2]] }), ev(1, 'setup_complete', { setup_id: id })] });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });

    // Resolve the slow first LedAPI.points: queued stale blink tick MUST be skipped (no ledClear), and [1,1] lights!
    ledClear.mockClear();
    await act(async () => { finishFirstBlink({ connected: true }); });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(ledClear).not.toHaveBeenCalled();
    expect(ledPoints).toHaveBeenLastCalledWith([{ row: 1, col: 1, color: 'black' }]);
  });
  it('serializes unmount LedAPI.clear behind slow BLINK_MS LedAPI.points even when activeRef is false', async () => {
    vi.useFakeTimers();
    const opts = base();
    const { rerender, unmount } = renderHook((p) => usePhysicalBaipu(p), { initialProps: opts });
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    const id = setupId();

    // Enter blinking state (setup_progress with extra stone) -> initial blink on -> interval off -> slow interval on
    rerender({ ...opts, syncEvents: [ev(0, 'setup_progress', { setup_id: id, missing: [], extra: [[0, 0, 2]] })] });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    // 450ms -> blink off (ledClear)
    await act(async () => { await vi.advanceTimersByTimeAsync(450); });
    let finishBlinkPoints!: (v: { connected: boolean }) => void;
    ledPoints.mockImplementationOnce(() => new Promise((r) => { finishBlinkPoints = r; }));
    // 900ms -> blink on (slow LedAPI.points from setInterval)
    await act(async () => { await vi.advanceTimersByTimeAsync(450); });
    expect(ledPoints).toHaveBeenLastCalledWith([{ row: 0, col: 0, color: 'remove' }]);

    ledClear.mockClear();
    unmount();
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    // Unmount clear must wait on ledTailRef until the in-flight blink LedAPI.points resolves!
    expect(ledClear).not.toHaveBeenCalled();

    await act(async () => { finishBlinkPoints({ connected: true }); });
    await act(async () => { await vi.advanceTimersByTimeAsync(20); });
    expect(ledClear).toHaveBeenCalledTimes(1);
  });
  it('fires onMatched synchronously even while MOVE_PENDING LedAPI.clear is stalled', async () => {
    const opts = base();
    const { rerender } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
    await settle();
    const id = setupId();

    rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: id })] });
    await settle();

    let finishClear!: (v: { connected: boolean }) => void;
    ledClear.mockImplementationOnce(() => new Promise((r) => { finishClear = r; }));
    ledClear.mockClear();

    rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: id }), ev(1, 'move_pending', { row: 1, col: 1 })] });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(ledClear).toHaveBeenCalledTimes(1);

    // Emit move_confirmed BEFORE LedAPI.clear resolves -> onMatched must fire synchronously!
    rerender({
      ...opts,
      syncEvents: [
        ev(0, 'setup_complete', { setup_id: id }),
        ev(1, 'move_pending', { row: 1, col: 1 }),
        ev(2, 'move_confirmed', { row: 1, col: 1, color: 1 }),
      ],
    });
    expect(opts.onMatched).toHaveBeenCalledTimes(1);

    await act(async () => { finishClear({ connected: true }); });
    await settle();
  });
  it('fast-advances monitorStep and next LED synchronously via subscribeVisionEvents without waiting for React re-render or duplicate reconciliation', async () => {
    const monitorStep = vi.fn().mockResolvedValue(undefined);
    (API as Record<string, unknown>).visionMonitorStep = monitorStep;
    const listeners = new Set<(event: VisionSyncEvent) => void>();
    const subscribe = (fn: (event: VisionSyncEvent) => void) => {
      listeners.add(fn);
      return () => { listeners.delete(fn); };
    };
    const emit = (e: VisionSyncEvent) => {
      for (const fn of Array.from(listeners)) fn(e);
    };
    try {
      const step0: BaipuStep = { kind: 'move', move_index: 0, property: 'B', row: 1, col: 1, color: 'B', removed: [], board_hash: 'h0' };
      const step1: BaipuStep = { kind: 'move', move_index: 1, property: 'W', row: 0, col: 2, color: 'W', removed: [], board_hash: 'h1' };
      const step2: BaipuStep = { kind: 'move', move_index: 2, property: 'B', row: 2, col: 0, color: 'B', removed: [], board_hash: 'h2' };
      const board1 = empty();
      board1[1][1] = 1;
      const onMatched = vi.fn(); // Intentionally does not immediately advance k!
      const opts0: PhysicalBaipuOptions = {
        ...base(),
        k: 0,
        board: empty(),
        step: step0,
        next: { row: 1, col: 1, color: 1 },
        nextStep: step1,
        subscribeVisionEvents: subscribe,
        onMatched,
      };
      const { rerender, result } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts0 });
      await settle();
      const id = setupId();

      emit(ev(0, 'setup_complete', { setup_id: id }));
      await settle();
      expect(result.current.phase).toBe('await');

      monitorStep.mockClear();
      ledPoints.mockClear();
      ledClear.mockClear();

      // Confirm move 0 directly over subscriber -> onMatched + step1 monitorStep + step1 LED fire immediately!
      act(() => {
        emit(ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 }));
        // Stale duplicate confirm on the same cell is safely ignored while optimistic await is active
        emit(ev(2, 'move_confirmed', { row: 1, col: 1, color: 1 }));
      });
      expect(onMatched).toHaveBeenCalledTimes(1);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(monitorStep).toHaveBeenCalledTimes(1);
      expect(monitorStep).toHaveBeenLastCalledWith({ armed: true, expected_board: board1 });
      expect(ledPoints).toHaveBeenCalledTimes(1);
      expect(ledPoints).toHaveBeenLastCalledWith([{ row: 0, col: 2, color: 'white' }]);
      expect(ledClear).not.toHaveBeenCalled();

      // When React commits k: 0 -> 1 cleanly, reconciliation MUST be a zero-op (no duplicate monitorStep/ledPoints)!
      rerender({ ...opts0, k: 1, board: board1, step: step1, next: { row: 0, col: 2, color: 2 }, nextStep: step2 });
      await settle();
      expect(monitorStep).toHaveBeenCalledTimes(1);
      expect(ledPoints).toHaveBeenCalledTimes(1);
      expect(result.current.phase).toBe('await');

      // Edge case: if user pauses at the reconciled boundary, PAUSE still reconciles cleanly!
      rerender({ ...opts0, k: 1, board: board1, step: step1, next: { row: 0, col: 2, color: 2 }, nextStep: step2, paused: true });
      await settle();
      expect(pause).toHaveBeenLastCalledWith(true);
    } finally {
      delete (API as Record<string, unknown>).visionMonitorStep;
    }
  });
  it('fast-advances only after postRemoved capture setup completes and falls back when nextStep has pre_removed', async () => {
    const monitorStep = vi.fn().mockResolvedValue(undefined);
    (API as Record<string, unknown>).visionMonitorStep = monitorStep;
    try {
      const capStep0: BaipuStep = { kind: 'move', move_index: 0, property: 'B', row: 1, col: 1, color: 'B', removed: [{ row: 0, col: 1 }], board_hash: 'h0' };
      const preStep1: BaipuStep = { kind: 'move', move_index: 1, property: 'W', row: 0, col: 1, color: 'W', pre_removed: [{ row: 0, col: 1 }], removed: [], board_hash: 'h1' };
      const simpleStep1: BaipuStep = { kind: 'move', move_index: 1, property: 'W', row: 0, col: 2, color: 'W', removed: [], board_hash: 'h1b' };
      const board0 = empty();
      board0[0][1] = 2;
      const postBoard = empty();
      postBoard[1][1] = 1;

      const onMatched = vi.fn();
      const opts: PhysicalBaipuOptions = {
        ...base(),
        k: 0,
        board: board0,
        step: capStep0,
        next: { row: 1, col: 1, color: 1 },
        nextStep: simpleStep1,
        onMatched,
      };
      const { rerender, result } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
      await settle();

      rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: setupId() })] });
      await settle();
      monitorStep.mockClear();
      ledPoints.mockClear();

      // Confirm capture placement -> must enter 'post' removal setup and NOT call onMatched or simpleStep1 yet
      rerender({ ...opts, syncEvents: [ev(0, 'setup_complete', { setup_id: setupId() }), ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 })] });
      await settle();
      expect(onMatched).not.toHaveBeenCalled();
      expect(result.current.stage).toBe('post');
      expect(monitorStep).not.toHaveBeenCalled();

      // Complete post removal -> onMatched + simpleStep1 fast-advance immediately!
      const postSetupId = setupId();
      rerender({
        ...opts,
        syncEvents: [ev(0, 'setup_complete', { setup_id: setupId() }), ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 }), ev(2, 'setup_complete', { setup_id: postSetupId })],
      });
      expect(onMatched).toHaveBeenCalledTimes(1);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(monitorStep).toHaveBeenCalledWith({ armed: true, expected_board: postBoard });
      expect(ledPoints).toHaveBeenLastCalledWith([{ row: 0, col: 2, color: 'white' }]);

      // If nextStep requires pre_removed, fast-advance skips and lets reconciliation enter setup('pre')
      const onMatched2 = vi.fn();
      const optsPre: PhysicalBaipuOptions = {
        ...base(),
        k: 0,
        board: empty(),
        step: { kind: 'move', move_index: 0, property: 'B', row: 1, col: 1, color: 'B', removed: [], board_hash: 'h0' },
        next: { row: 1, col: 1, color: 1 },
        nextStep: preStep1,
        onMatched: onMatched2,
      };
      const r2 = renderHook(p => usePhysicalBaipu(p), { initialProps: optsPre });
      await settle();
      const id2 = setupId();
      r2.rerender({ ...optsPre, syncEvents: [ev(0, 'setup_complete', { setup_id: id2 })] });
      await settle();
      monitorStep.mockClear();
      r2.rerender({ ...optsPre, syncEvents: [ev(0, 'setup_complete', { setup_id: id2 }), ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 })] });
      await settle();
      expect(onMatched2).toHaveBeenCalledTimes(1);
      expect(r2.result.current.phase).toBe('advancing');
      expect(monitorStep).not.toHaveBeenCalled();
    } finally {
      delete (API as Record<string, unknown>).visionMonitorStep;
    }
  });
  it('reconciles back cleanly when fast-advance is superseded by pause or undo before cursor commit', async () => {
    const monitorStep = vi.fn().mockResolvedValue(undefined);
    (API as Record<string, unknown>).visionMonitorStep = monitorStep;
    const listeners = new Set<(event: VisionSyncEvent) => void>();
    const subscribe = (fn: (event: VisionSyncEvent) => void) => {
      listeners.add(fn);
      return () => { listeners.delete(fn); };
    };
    const emit = (e: VisionSyncEvent) => {
      for (const fn of Array.from(listeners)) fn(e);
    };
    try {
      const step0: BaipuStep = { kind: 'move', move_index: 0, property: 'B', row: 1, col: 1, color: 'B', removed: [], board_hash: 'h0' };
      const step1: BaipuStep = { kind: 'move', move_index: 1, property: 'W', row: 0, col: 2, color: 'W', removed: [], board_hash: 'h1' };
      const board1 = empty();
      board1[1][1] = 1;
      const opts0: PhysicalBaipuOptions = {
        ...base(),
        k: 0,
        board: empty(),
        step: step0,
        next: { row: 1, col: 1, color: 1 },
        nextStep: step1,
        subscribeVisionEvents: subscribe,
        onMatched: vi.fn(),
      };
      const { rerender, result } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts0 });
      await settle();
      emit(ev(0, 'setup_complete', { setup_id: setupId() }));
      await settle();

      act(() => emit(ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 })));
      await settle();

      // Suppose user clicked Undo/reset at k=1 back to k=0 (revision bump) -> re-enters authoritative setup!
      rerender({ ...opts0, k: 1, board: board1, step: step1, next: { row: 0, col: 2, color: 2 }, nextStep: undefined });
      await settle();
      setup.mockClear();
      rerender({ ...opts0, k: 0, revision: 1 });
      await settle();
      expect(setup).toHaveBeenCalledTimes(1);
      expect(result.current.phase).toBe('setup');
    } finally {
      delete (API as Record<string, unknown>).visionMonitorStep;
    }
  });
  it('guards against double synchronous move_confirmed before React cursor commit and drops stale queued LEDs', async () => {
    const monitorStep = vi.fn().mockResolvedValue(undefined);
    (API as Record<string, unknown>).visionMonitorStep = monitorStep;

    const listeners = new Set<(event: VisionSyncEvent) => void>();
    const subscribe = (fn: (event: VisionSyncEvent) => void) => {
      listeners.add(fn);
      return () => { listeners.delete(fn); };
    };
    const emit = (e: VisionSyncEvent) => {
      for (const fn of Array.from(listeners)) fn(e);
    };

    try {
      const step0: BaipuStep = { kind: 'move', move_index: 0, property: 'B', row: 1, col: 1, color: 'B', removed: [], board_hash: 'h0' };
      const step1: BaipuStep = { kind: 'move', move_index: 1, property: 'W', row: 0, col: 2, color: 'W', removed: [], board_hash: 'h1' };
      const board1 = empty();
      board1[1][1] = 1;
      const onMatched = vi.fn();
      const opts: PhysicalBaipuOptions = {
        ...base(),
        k: 0,
        board: empty(),
        step: step0,
        next: { row: 1, col: 1, color: 1 },
        nextStep: step1,
        subscribeVisionEvents: subscribe,
        onMatched,
      };
      const { rerender } = renderHook(p => usePhysicalBaipu(p), { initialProps: opts });
      await settle();
      emit(ev(0, 'setup_complete', { setup_id: setupId() }));
      await settle();
      monitorStep.mockClear();
      ledPoints.mockClear();

      // Double synchronous move_confirmed before React commits k -> 1:
      // 1st advances optimistically to expected_board=board1 (pre-step1 state); 2nd must NOT fast-advance again!
      act(() => {
        emit(ev(1, 'move_confirmed', { row: 1, col: 1, color: 1 }));
        emit(ev(2, 'move_confirmed', { row: 0, col: 2, color: 2 }));
      });
      await settle();
      expect(onMatched).toHaveBeenCalledTimes(2);
      expect(monitorStep).toHaveBeenCalledTimes(1);
      expect(monitorStep).toHaveBeenCalledWith({ armed: true, expected_board: board1 });

      // Settle at k=1, then hang PAUSE's RPC while a newer hintKey fast-path updates LEDs:
      // the delayed queued PAUSE LED command must NOT overwrite the newer fast-path LEDs.
      rerender({ ...opts, k: 1, board: board1, step: step1, next: { row: 0, col: 2, color: 2 }, nextStep: undefined });
      await settle();
      let resolvePause: (() => void) | null = null;
      pause.mockImplementationOnce(() => new Promise<void>(resolve => { resolvePause = resolve; }));

      rerender({
        ...opts,
        k: 1,
        board: board1,
        step: step1,
        next: { row: 0, col: 2, color: 2 },
        nextStep: undefined,
        paused: true,
        hintLeds: [{ row: 1, col: 1, color: 'white' }],
        hintBlink: false,
      });
      await act(async () => { await slow(15); });
      expect(resolvePause).not.toBeNull();

      rerender({
        ...opts,
        k: 1,
        board: board1,
        step: step1,
        next: { row: 0, col: 2, color: 2 },
        nextStep: undefined,
        paused: true,
        hintLeds: [{ row: 2, col: 2, color: 'black' }],
        hintBlink: false,
      });
      await act(async () => { await slow(15); });
      expect(ledPoints).toHaveBeenLastCalledWith([{ row: 2, col: 2, color: 'black' }]);
      ledPoints.mockClear();
      ledClear.mockClear();

      await act(async () => {
        resolvePause?.();
        await slow(20);
      });
      expect(ledPoints).not.toHaveBeenCalled();
      expect(ledClear).not.toHaveBeenCalled();
    } finally {
      delete (API as Record<string, unknown>).visionMonitorStep;
    }
  });
});
