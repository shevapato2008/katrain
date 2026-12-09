import { act, renderHook } from '@testing-library/react';
import { StrictMode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import type { BaipuLoadResponse, BaipuStep } from '../../api/baipuApi';
import type { GeometryStatus } from '../../api/geometryApi';
import type { RankedCandidatePoint } from '../../features/analysis/kioskCandidates';
import type { VisionStatus } from '../context/VisionContext';
import type { PhysicalBaipuOptions, PhysicalBaipuState } from './usePhysicalBaipu';
import type { VisionSyncState } from './useVisionSync';

const {
  mockBaipuLoad,
  mockUseOptionalVision,
  mockUseOptionalGeometry,
  mockUseVisionSync,
  mockUsePhysicalBaipu,
  mockRelight,
} = vi.hoisted(() => ({
  mockBaipuLoad: vi.fn(),
  mockUseOptionalVision: vi.fn(),
  mockUseOptionalGeometry: vi.fn(),
  mockUseVisionSync: vi.fn(),
  mockUsePhysicalBaipu: vi.fn(),
  mockRelight: vi.fn(),
}));

vi.mock('../../api/ledApi', () => ({
  REPORT_HINT_LED_COLORS: [
    'red',
    'hint_orange',
    'hint_yellow',
    'green',
    'hint_cyan',
    'hint_blue',
    'hint_violet',
  ] as const,
  LedAPI: { points: vi.fn(), clear: vi.fn() },
}));

vi.mock('../../api/baipuApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/baipuApi')>();
  return {
    ...actual,
    BaipuAPI: {
      ...actual.BaipuAPI,
      load: (...args: unknown[]) => mockBaipuLoad(...args),
    },
  };
});

vi.mock('../context/VisionContext', () => ({
  useOptionalVision: () => mockUseOptionalVision(),
}));

vi.mock('../context/GeometryContext', () => ({
  useOptionalGeometry: () => mockUseOptionalGeometry(),
}));

vi.mock('./useVisionSync', () => ({
  useVisionSync: (...args: unknown[]) => mockUseVisionSync(...args),
}));

vi.mock('./usePhysicalBaipu', () => ({
  usePhysicalBaipu: (opts: PhysicalBaipuOptions) => mockUsePhysicalBaipu(opts),
}));

import {
  playedMovesBefore,
  stepIndexForMove,
  useReportPhysicalBoard,
  type UseReportPhysicalBoardOptions,
} from './useReportPhysicalBoard';

const step = (overrides: Partial<BaipuStep> = {}): BaipuStep => ({
  kind: 'move',
  move_index: 0,
  property: 'B',
  row: 3,
  col: 15,
  color: 'B',
  removed: [],
  board_hash: 'h',
  ...overrides,
});

const readyVision = (overrides: Partial<VisionStatus> = {}) => ({
  visionStatus: {
    enabled: true,
    cameraConnected: true,
    poseLocked: true,
    syncState: 'idle',
    boundSessionId: null,
    recognitionReady: true,
    ledConnected: true,
    ...overrides,
  },
  loaded: true,
  isVisionEnabled: overrides.enabled ?? true,
  refreshStatus: vi.fn(),
});

const readyGeometry = (overrides: Partial<GeometryStatus> = {}) => ({
  status: {
    phase: 'ready',
    session_calibrated: true,
    last_valid: true,
    capabilities: { camera_ready: true, led_ready: true, geometry_ready: true },
    ...overrides,
  } as GeometryStatus,
  loaded: true,
});

const candidate = (move: string, row: number, col: number, rank: number): RankedCandidatePoint => ({
  move,
  rank,
  coords: [col, 18 - row],
  vision_rc: [row, col],
});

let lastPhysicalOpts: PhysicalBaipuOptions | null = null;
let mockPhysicalState: PhysicalBaipuState;
let mockVisionSyncState: VisionSyncState;

const defaultOptions = (overrides: Partial<UseReportPhysicalBoardOptions> = {}): UseReportPhysicalBoardOptions => ({
  identity: 'report:1',
  sgf: '(;FF[4]SZ[19];B[pd];W[dp])',
  boardSize: 19,
  currentMove: 0,
  onMoveChange: vi.fn(),
  showAiMarkers: false,
  tryMoveMode: false,
  activeMove: null,
  rankedCandidates: [],
  onEnterPhysical: vi.fn(),
  ...overrides,
});

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

beforeEach(() => {
  vi.clearAllMocks();
  lastPhysicalOpts = null;
  mockPhysicalState = {
    phase: 'off',
    reason: null,
    stage: null,
    target: null,
    missing: [],
    extra: [],
    wrong: null,
    stuck: false,
    ledOk: true,
    relight: mockRelight,
    recheck: vi.fn(),
  };
  mockVisionSyncState = {
    syncEvents: [],
    latestEvent: null,
    setupProgress: null,
    isSetupComplete: false,
    connected: true,
    bindState: 'idle',
    retryBind: vi.fn(async () => false),
  };

  mockUseOptionalVision.mockReturnValue(readyVision());
  mockUseOptionalGeometry.mockReturnValue(readyGeometry());
  mockUseVisionSync.mockImplementation(() => mockVisionSyncState);
  mockUsePhysicalBaipu.mockImplementation((opts: PhysicalBaipuOptions) => {
    lastPhysicalOpts = opts;
    return mockPhysicalState;
  });
  mockBaipuLoad.mockResolvedValue({
    board_size: 19,
    steps: [
      step({ kind: 'move', move_index: 0, property: 'B', row: 3, col: 15, color: 'B' }), // Q16
      step({ kind: 'move', move_index: 1, property: 'W', row: 15, col: 3, color: 'W' }), // D4
    ],
    meta: {
      player_black: 'B',
      player_white: 'W',
      result: '',
      handicap: 0,
      komi: 7.5,
      ruleset: 'chinese',
    },
  } satisfies BaipuLoadResponse);
});

describe('playedMovesBefore & stepIndexForMove', () => {
  it('handles handicap setups, leading/mid-game AE clears, and passes identically', () => {
    const steps: BaipuStep[] = [
      step({ kind: 'setup', property: 'AB', row: 3, col: 15, color: 'B' }), // idx 0
      step({ kind: 'clear', property: 'AE', row: null, col: null, color: null, removed: [{ row: 3, col: 15 }] }), // idx 1
      step({ kind: 'setup', property: 'AB', row: 15, col: 3, color: 'B' }), // idx 2
      step({ kind: 'move', property: 'W', row: 3, col: 3, color: 'W' }),   // idx 3 (move 1)
      step({ kind: 'clear', property: 'AE', row: null, col: null, color: null, removed: [{ row: 15, col: 3 }] }), // idx 4
      step({ kind: 'pass', property: 'B', row: null, col: null, color: 'B' }), // idx 5 (move 2)
      step({ kind: 'move', property: 'W', row: 15, col: 15, color: 'W' }), // idx 6 (move 3)
    ];

    expect(stepIndexForMove(steps, 0)).toBe(3);
    expect(playedMovesBefore(steps, 3)).toBe(0);

    expect(stepIndexForMove(steps, 1)).toBe(5);
    expect(playedMovesBefore(steps, 4)).toBe(1);
    expect(playedMovesBefore(steps, 5)).toBe(1);

    expect(stepIndexForMove(steps, 2)).toBe(6);
    expect(playedMovesBefore(steps, 6)).toBe(2);

    expect(stepIndexForMove(steps, 3)).toBe(7);
    expect(playedMovesBefore(steps, 7)).toBe(3);
    expect(playedMovesBefore(steps, 99)).toBe(3);
    expect(stepIndexForMove([], 0)).toBe(0);
  });
});

describe('useReportPhysicalBoard', () => {
  it('stays idle and disables VisionSync WS when OFF, then loads steps once and guides on toggle ON', async () => {
    const opts = defaultOptions();
    const { result } = renderHook((p) => useReportPhysicalBoard(p), { initialProps: opts });

    expect(result.current.enabled).toBe(false);
    expect(result.current.statusLabel).toBeNull();
    expect(result.current.notice).toBeNull();
    expect(mockBaipuLoad).not.toHaveBeenCalled();
    expect(mockUseVisionSync).toHaveBeenLastCalledWith(null, undefined, undefined, false, { publishEvents: 'none' });
    expect(lastPhysicalOpts?.enabled).toBe(false);

    await act(async () => {
      result.current.toggle();
    });

    expect(opts.onEnterPhysical).toHaveBeenCalledTimes(1);
    expect(mockBaipuLoad).toHaveBeenCalledTimes(1);
    expect(mockBaipuLoad).toHaveBeenCalledWith({ sgf: opts.sgf });
    expect(result.current.enabled).toBe(true);
    expect(result.current.statusLabel).toBe('实体盘 · 待摆 黑 Q16');
    expect(mockUseVisionSync).toHaveBeenLastCalledWith(null, undefined, undefined, true, { publishEvents: 'none' });
    expect(lastPhysicalOpts?.enabled).toBe(true);
    expect((lastPhysicalOpts as PhysicalBaipuOptions & { hintBlink?: boolean })?.hintBlink).toBe(false);
    expect(lastPhysicalOpts?.paused).toBe(false);

    // Toggle OFF and back ON does not reload cached steps.
    act(() => result.current.toggle());
    expect(result.current.enabled).toBe(false);
    expect(result.current.statusLabel).toBeNull();

    await act(async () => {
      result.current.toggle();
    });
    expect(mockBaipuLoad).toHaveBeenCalledTimes(1);
    expect(result.current.enabled).toBe(true);
  });

  it('maps up to 7 ranked candidates to REPORT_HINT_LED_COLORS with steady hintBlink: false and pauses recognition', async () => {
    const candidates = [
      candidate('Q16', 3, 15, 1),
      candidate('D4', 15, 3, 2),
      candidate('Q4', 15, 15, 3),
      candidate('D16', 3, 3, 4),
      candidate('K10', 9, 9, 5),
      candidate('Q10', 9, 15, 6),
      candidate('D10', 9, 3, 7),
      candidate('K4', 15, 9, 8),
    ];
    const opts = defaultOptions({ rankedCandidates: candidates });
    const { result, rerender } = renderHook((p) => useReportPhysicalBoard(p), { initialProps: opts });

    await act(async () => {
      result.current.toggle();
    });
    expect(lastPhysicalOpts?.hintLeds).toEqual([]);
    expect(lastPhysicalOpts?.paused).toBe(false);

    rerender({ ...opts, showAiMarkers: true });
    expect(result.current.statusLabel).toBe('实体盘 · 支招（亮候选灯）');
    expect(lastPhysicalOpts?.paused).toBe(true);
    expect((lastPhysicalOpts as PhysicalBaipuOptions & { hintBlink?: boolean })?.hintBlink).toBe(false);
    expect(lastPhysicalOpts?.hintLeds).toEqual([
      { row: 3, col: 15, color: 'red' },
      { row: 15, col: 3, color: 'hint_orange' },
      { row: 15, col: 15, color: 'hint_yellow' },
      { row: 3, col: 3, color: 'green' },
      { row: 9, col: 9, color: 'hint_cyan' },
      { row: 9, col: 15, color: 'hint_blue' },
      { row: 9, col: 3, color: 'hint_violet' },
    ]);

    // tryMoveMode or activeMove pauses recognition with empty hintLeds.
    rerender({ ...opts, showAiMarkers: true, tryMoveMode: true });
    expect(lastPhysicalOpts?.paused).toBe(true);
    expect(lastPhysicalOpts?.hintLeds).toEqual([]);
    expect(result.current.statusLabel).toBe('实体盘 · 暂停识子');

    rerender({ ...opts, showAiMarkers: true, tryMoveMode: false, activeMove: 'Q16' });
    expect(lastPhysicalOpts?.paused).toBe(true);
    expect(lastPhysicalOpts?.hintLeds).toEqual([]);
    expect(result.current.statusLabel).toBe('实体盘 · 暂停识子');

    // Closing overlays resumes recognition and guide step.
    rerender({ ...opts, showAiMarkers: false, tryMoveMode: false, activeMove: null });
    expect(lastPhysicalOpts?.paused).toBe(false);
    expect(lastPhysicalOpts?.hintLeds).toEqual([]);
    expect(result.current.statusLabel).toBe('实体盘 · 待摆 黑 Q16');
  });

  it('advances stepIndex and calls onMoveChange onMatched, and pauses at isDone with hintLeds without double-match', async () => {
    const onMoveChange = vi.fn();
    const candidates = [candidate('K10', 9, 9, 1)];
    let currentMove = 0;
    const { result, rerender } = renderHook(
      (p) => useReportPhysicalBoard(p),
      { initialProps: defaultOptions({ currentMove, onMoveChange, rankedCandidates: candidates }) },
    );

    await act(async () => {
      result.current.toggle();
    });
    expect(lastPhysicalOpts?.k).toBe(0);

    // Match move 1 -> advances to move 1 (white D4)
    act(() => lastPhysicalOpts!.onMatched());
    expect(onMoveChange).toHaveBeenCalledWith(1);
    currentMove = 1;
    rerender(defaultOptions({ currentMove, onMoveChange, rankedCandidates: candidates }));
    expect(lastPhysicalOpts?.k).toBe(1);
    expect(result.current.statusLabel).toBe('实体盘 · 待摆 白 D4');

    // Match move 2 -> reaches isDone (k = 2 === steps.length)
    act(() => lastPhysicalOpts!.onMatched());
    expect(onMoveChange).toHaveBeenCalledWith(2);
    currentMove = 2;
    rerender(defaultOptions({ currentMove, onMoveChange, rankedCandidates: candidates, showAiMarkers: true }));

    expect(lastPhysicalOpts?.k).toBe(2);
    expect(lastPhysicalOpts?.paused).toBe(true);
    expect(lastPhysicalOpts?.step).toBeUndefined();
    expect(lastPhysicalOpts?.next).toBeNull();
    expect(lastPhysicalOpts?.hintLeds).toEqual([{ row: 9, col: 9, color: 'red' }]);
    expect(result.current.statusLabel).toBe('实体盘 · 已摆完');

    // Guard prevents double-matching once done.
    onMoveChange.mockClear();
    act(() => lastPhysicalOpts!.onMatched());
    expect(onMoveChange).not.toHaveBeenCalled();
  });

  it('calls onMatchedSound alongside single-arg onMoveChange ONLY on move steps where nextMove > prevMove', async () => {
    const onMoveChange = vi.fn();
    const onMatchedSound = vi.fn();
    mockBaipuLoad.mockResolvedValueOnce({
      board_size: 19,
      steps: [
        step({ kind: 'move', move_index: 0, property: 'B', row: 3, col: 15, color: 'B' }), // idx 0: move 1
        step({ kind: 'clear', move_index: 0, property: 'AE', row: null, col: null, color: null, removed: [{ row: 3, col: 15 }] }), // idx 1: clear
        step({ kind: 'setup', move_index: 0, property: 'AB', row: 15, col: 15, color: 'B' }), // idx 2: setup
        step({ kind: 'pass', move_index: 1, property: 'W', row: null, col: null, color: 'W' }), // idx 3: pass (move 2)
        step({ kind: 'move', move_index: 2, property: 'B', row: 15, col: 3, color: 'B' }), // idx 4: move 3
      ],
      meta: { player_black: 'B', player_white: 'W', result: '', handicap: 0, komi: 7.5, ruleset: 'chinese' },
    });

    const { result } = renderHook(
      (p) => useReportPhysicalBoard(p),
      { initialProps: defaultOptions({ onMoveChange, onMatchedSound }) },
    );
    await act(async () => {
      result.current.toggle();
    });

    // Step 0: move -> nextMove === 1 > 0 -> fires onMatchedSound(1) alongside single-arg onMoveChange(1)
    act(() => lastPhysicalOpts!.onMatched());
    expect(onMatchedSound).toHaveBeenCalledExactlyOnceWith(1);
    expect(onMoveChange).toHaveBeenLastCalledWith(1);
    expect(onMoveChange.mock.calls.at(-1)).toHaveLength(1);

    // Step 1: clear -> nextMove === 1 === prevMove -> NO sound
    onMatchedSound.mockClear();
    act(() => lastPhysicalOpts!.onMatched());
    expect(onMatchedSound).not.toHaveBeenCalled();
    expect(onMoveChange).toHaveBeenLastCalledWith(1);

    // Step 2: setup -> nextMove === 1 === prevMove -> NO sound
    act(() => lastPhysicalOpts!.onMatched());
    expect(onMatchedSound).not.toHaveBeenCalled();
    expect(onMoveChange).toHaveBeenLastCalledWith(1);

    // Step 3: pass -> nextMove === 2 > 1, but kind === 'pass' -> NO stone sound
    act(() => lastPhysicalOpts!.onMatched());
    expect(onMatchedSound).not.toHaveBeenCalled();
    expect(onMoveChange).toHaveBeenLastCalledWith(2);

    // Step 4: move -> nextMove === 3 > 2 -> fires onMatchedSound(3)
    act(() => lastPhysicalOpts!.onMatched());
    expect(onMatchedSound).toHaveBeenCalledExactlyOnceWith(3);
    expect(onMoveChange).toHaveBeenLastCalledWith(3);
  });

  it('syncs stepIndex and increments revision on manual cursor jumps', async () => {
    const opts = defaultOptions();
    const { result, rerender } = renderHook((p) => useReportPhysicalBoard(p), { initialProps: opts });

    await act(async () => {
      result.current.toggle();
    });
    const initialRev = lastPhysicalOpts?.revision ?? 0;
    expect(lastPhysicalOpts?.k).toBe(0);

    rerender({ ...opts, currentMove: 2 });
    expect(lastPhysicalOpts?.k).toBe(2);
    expect(lastPhysicalOpts?.revision).toBe(initialRev + 1);
    expect(result.current.statusLabel).toBe('实体盘 · 已摆完');

    rerender({ ...opts, currentMove: 1 });
    expect(lastPhysicalOpts?.k).toBe(1);
    expect(lastPhysicalOpts?.revision).toBe(initialRev + 2);
    expect(result.current.statusLabel).toBe('实体盘 · 待摆 白 D4');
  });

  it('resets state synchronously on identity change without torn window', async () => {
    const opts = defaultOptions({ identity: 'report:1' });
    const { result, rerender } = renderHook((p) => useReportPhysicalBoard(p), { initialProps: opts });

    await act(async () => {
      result.current.toggle();
    });
    expect(result.current.enabled).toBe(true);

    rerender({ ...opts, identity: 'report:2' });
    expect(result.current.enabled).toBe(false);
    expect(result.current.statusLabel).toBeNull();
    expect(result.current.notice).toBeNull();

    // Switching back to previous identity stays cleanly reset.
    rerender({ ...opts, identity: 'report:1' });
    expect(result.current.enabled).toBe(false);
  });

  it('computes disabled, disabledReason, and needsCalibration across missing VisionProvider, non-19x19, and geometry states', () => {
    // Missing VisionProvider (useOptionalVision returns undefined) keeps disabled === false
    mockUseOptionalVision.mockReturnValue(undefined);
    const { result, rerender } = renderHook((p) => useReportPhysicalBoard(p), { initialProps: defaultOptions() });
    expect(result.current.disabled).toBe(false);
    expect(result.current.disabledReason).toBeUndefined();

    // VisionProvider present with enabled: false disables button
    mockUseOptionalVision.mockReturnValue(readyVision({ enabled: false, recognitionReady: false }));
    rerender(defaultOptions());
    expect(result.current.disabled).toBe(true);
    expect(result.current.disabledReason).toBe('没接摄像头');

    // Non-19x19 board disables button
    mockUseOptionalVision.mockReturnValue(readyVision());
    rerender(defaultOptions({ boardSize: 13 }));
    expect(result.current.disabled).toBe(true);
    expect(result.current.disabledReason).toContain('13');

    // Missing SGF disables button
    rerender(defaultOptions({ sgf: null }));
    expect(result.current.disabled).toBe(true);
    expect(result.current.disabledReason).toBe('这一局还没读到谱');

    // Calibration gate activates only when enabled && visionEnabled && !geometryConfirmed
    mockUseOptionalGeometry.mockReturnValue(readyGeometry({ phase: 'required', session_calibrated: false }));
    rerender(defaultOptions());
    expect(result.current.disabled).toBe(false);
    expect(result.current.needsCalibration).toBe(false);
    act(() => result.current.toggle());
    expect(result.current.needsCalibration).toBe(true);
    act(() => result.current.disable());
    expect(result.current.enabled).toBe(false);
    expect(result.current.needsCalibration).toBe(false);
  });

  it('handles BaipuAPI.load pending cleanup, rejection, and non-19x19 response', async () => {
    const req = deferred<BaipuLoadResponse>();
    mockBaipuLoad.mockReturnValueOnce(req.promise);
    const { result } = renderHook((p) => useReportPhysicalBoard(p), { initialProps: defaultOptions() });

    act(() => result.current.toggle());
    expect(result.current.notice).toEqual({ kind: 'loading', message: '正在读这份谱' });
    expect(result.current.statusLabel).toBe('实体盘 · 准备中');

    // Cancel while loading -> cleanup resets loading
    act(() => result.current.disable());
    expect(result.current.enabled).toBe(false);
    expect(result.current.notice).toBeNull();

    // Rejection surfaces error notice
    mockBaipuLoad.mockRejectedValueOnce(new Error('network_down'));
    await act(async () => {
      result.current.toggle();
    });
    expect(result.current.statusLabel).toBe('实体盘 · 加载失败');
    expect(result.current.notice).toEqual({ kind: 'error', message: 'network_down' });

    // Non-19x19 response from BaipuAPI.load sets loading false and surfaces error notice
    act(() => result.current.disable());
    mockBaipuLoad.mockResolvedValueOnce({
      board_size: 13,
      steps: [],
      meta: { player_black: 'B', player_white: 'W', result: '', handicap: 0, komi: 7.5, ruleset: 'chinese' },
    });
    await act(async () => {
      result.current.toggle();
    });
    expect(result.current.statusLabel).toBe('实体盘 · 加载失败');
    expect(result.current.notice).toEqual({
      kind: 'error',
      message: '这是 13 路的谱 —— 实体盘只摆得了 19 路',
    });
  });

  it('survives StrictMode double-invocation without wedging loading state', async () => {
    const opts = defaultOptions();
    const { result } = renderHook((p) => useReportPhysicalBoard(p), {
      initialProps: opts,
      wrapper: StrictMode,
    });

    await act(async () => {
      result.current.toggle();
    });

    expect(result.current.enabled).toBe(true);
    expect(result.current.statusLabel).toBe('实体盘 · 待摆 黑 Q16');
    expect(result.current.notice).toBeNull();
  });

  it('gates notice cleanly across connecting, clean await/entry, paused, setup, wrong, capture, and stuck', async () => {
    mockVisionSyncState = { ...mockVisionSyncState, connected: false };
    const { result, rerender } = renderHook((p) => useReportPhysicalBoard(p), { initialProps: defaultOptions() });

    await act(async () => {
      result.current.toggle();
    });
    expect(result.current.statusLabel).toBe('实体盘 · 连接中');
    expect(result.current.notice).toEqual({ kind: 'connecting', message: '正在连接摄像头' });

    // Connected + clean initial entry convergence -> notice must be null
    mockVisionSyncState = { ...mockVisionSyncState, connected: true };
    mockPhysicalState = { ...mockPhysicalState, phase: 'setup', reason: 'entry', missing: [], extra: [], wrong: null, stuck: false };
    rerender(defaultOptions());
    expect(result.current.notice).toBeNull();

    // Clean await -> notice must be null
    mockPhysicalState = { ...mockPhysicalState, phase: 'await', reason: null };
    rerender(defaultOptions());
    expect(result.current.notice).toBeNull();

    // Paused -> notice must be null even if stale arrays exist
    mockPhysicalState = { ...mockPhysicalState, phase: 'paused', missing: [[3, 15]], stuck: true };
    rerender(defaultOptions({ showAiMarkers: true }));
    expect(result.current.notice).toBeNull();

    // Setup mismatch -> notice kind 'setup'
    mockPhysicalState = { ...mockPhysicalState, phase: 'setup', reason: 'entry', missing: [[3, 15]], extra: [], wrong: null, stuck: false };
    rerender(defaultOptions());
    expect(result.current.notice).toMatchObject({ kind: 'setup' });
    expect(result.current.notice?.canRelight).toBeUndefined();

    // Wrong stone -> notice kind 'wrong'
    mockPhysicalState = { ...mockPhysicalState, phase: 'setup', reason: 'wrong', missing: [], extra: [[3, 3, 1]], wrong: [3, 3], stuck: false };
    rerender(defaultOptions());
    expect(result.current.notice).toMatchObject({ kind: 'wrong' });

    // Capture removal -> notice kind 'capture'
    mockPhysicalState = { ...mockPhysicalState, phase: 'setup', reason: 'capture', missing: [], extra: [[15, 3, 2]], wrong: null, stuck: false };
    rerender(defaultOptions());
    expect(result.current.notice).toMatchObject({ kind: 'capture' });

    // Stuck in await -> notice with canRelight: true and relight() delegates
    mockPhysicalState = { ...mockPhysicalState, phase: 'await', reason: null, missing: [], extra: [], wrong: null, stuck: true };
    rerender(defaultOptions());
    expect(result.current.notice).toMatchObject({ kind: 'setup', canRelight: true });
    act(() => result.current.relight());
    expect(mockRelight).toHaveBeenCalledTimes(1);
  });

  it('uses publishEvents: none and passes nextStep + subscribeVisionEvents to usePhysicalBaipu', async () => {
    const mockSubscribe = vi.fn(() => () => {});
    mockVisionSyncState = { ...mockVisionSyncState, subscribe: mockSubscribe };
    const { result } = renderHook((p) => useReportPhysicalBoard(p), { initialProps: defaultOptions() });

    await act(async () => {
      result.current.toggle();
    });
    await act(async () => {
      await Promise.resolve();
    });

    expect(mockUseVisionSync).toHaveBeenCalledWith(null, undefined, undefined, true, { publishEvents: 'none' });
    expect(lastPhysicalOpts?.subscribeVisionEvents).toBe(mockSubscribe);
    expect(lastPhysicalOpts?.nextStep?.row).toBe(15);
    expect(lastPhysicalOpts?.nextStep?.col).toBe(3);
  });
});
