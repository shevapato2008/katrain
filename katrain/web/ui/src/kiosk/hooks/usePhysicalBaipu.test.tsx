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
});
