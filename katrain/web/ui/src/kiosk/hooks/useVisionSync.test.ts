import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { API } from '../../api';
import { useVisionSync } from './useVisionSync';

const deferred = () => {
  let resolve!: () => void;
  const promise = new Promise<void>(r => { resolve = r; });
  return { promise, resolve };
};

describe('vision binding preparation', () => {
  beforeEach(() => {
    vi.stubGlobal('WebSocket', class { close() {} });
    vi.spyOn(API, 'visionUnbind').mockResolvedValue(undefined);
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it('reports preparation until bind resolves and then invokes the completion callback', async () => {
    const binding = deferred();
    vi.spyOn(API, 'visionBind').mockReturnValue(binding.promise);
    const onBound = vi.fn().mockResolvedValue(undefined);
    const { result } = renderHook(() => useVisionSync('original', onBound));
    expect(result.current.bindState).toBe('preparing');
    expect(onBound).not.toHaveBeenCalled();
    await act(async () => binding.resolve());
    expect(result.current.bindState).toBe('ready');
    expect(onBound).toHaveBeenCalledWith('original');
  });

  it('a failed initial bind can be retried without submitting a move or duplicating a pending bind', async () => {
    const binding = deferred();
    const bind = vi.spyOn(API, 'visionBind').mockRejectedValueOnce(new Error('reference unavailable'))
      .mockReturnValueOnce(binding.promise);
    const confirm = vi.spyOn(API, 'confirmLocalMove');
    const { result } = renderHook(() => useVisionSync('original'));
    await waitFor(() => expect(result.current.bindState).toBe('error'));
    act(() => { result.current.retryBind(); result.current.retryBind(); });
    expect(result.current.bindState).toBe('preparing');
    expect(bind).toHaveBeenCalledTimes(2);
    expect(confirm).not.toHaveBeenCalled();
    await act(async () => binding.resolve());
    expect(result.current.bindState).toBe('ready');
  });

  it('retry reports actual bind success and does not resolve true while preparation is pending', async () => {
    const binding = deferred();
    vi.spyOn(API, 'visionBind').mockResolvedValueOnce(undefined).mockReturnValueOnce(binding.promise);
    const { result } = renderHook(() => useVisionSync('original'));
    await waitFor(() => expect(result.current.bindState).toBe('ready'));
    let retry!: Promise<boolean>;
    act(() => { retry = result.current.retryBind(); });
    expect(result.current.bindState).toBe('preparing');
    await act(async () => binding.resolve());
    expect(await retry).toBe(true);
  });

  it('a late bind from the previous session cannot complete the new session', async () => {
    const old = deferred();
    vi.spyOn(API, 'visionBind').mockReturnValueOnce(old.promise).mockResolvedValue(undefined);
    const onBound = vi.fn().mockResolvedValue(undefined);
    const { result, rerender } = renderHook(({ id }) => useVisionSync(id, onBound), { initialProps: { id: 'old' } });
    rerender({ id: 'new' });
    await waitFor(() => expect(result.current.bindState).toBe('ready'));
    await act(async () => old.resolve());
    expect(onBound).toHaveBeenCalledTimes(1);
    expect(onBound).toHaveBeenCalledWith('new');
  });
});

describe('same-session game replacement', () => {
  beforeEach(() => {
    vi.stubGlobal('WebSocket', class { close() {} });
    vi.spyOn(API, 'visionUnbind').mockResolvedValue(undefined);
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it('automatically runs the normal bind again for a new game without closing the socket or unbinding it', async () => {
    const next = deferred();
    const bind = vi.spyOn(API, 'visionBind').mockResolvedValueOnce(undefined).mockReturnValueOnce(next.promise);
    const onBound = vi.fn().mockResolvedValue(undefined);
    const { result, rerender } = renderHook(({ game }) => useVisionSync('same-session', onBound, game),
      { initialProps: { game: 'game-1' } });
    await waitFor(() => expect(result.current.bindState).toBe('ready'));
    rerender({ game: 'game-2' });
    expect(result.current.bindState).toBe('preparing');
    expect(bind).toHaveBeenCalledTimes(2);
    expect(API.visionUnbind).not.toHaveBeenCalled();
    await act(async () => next.resolve());
    expect(result.current.bindState).toBe('ready');
    expect(onBound).toHaveBeenCalledTimes(2);
  });

  it('queues the new game bind after an old pending response and never marks the old game ready', async () => {
    const old = deferred(), next = deferred();
    const bind = vi.spyOn(API, 'visionBind').mockReturnValueOnce(old.promise).mockReturnValueOnce(next.promise);
    const onBound = vi.fn().mockResolvedValue(undefined);
    const { result, rerender } = renderHook(({ game }) => useVisionSync('same-session', onBound, game),
      { initialProps: { game: 'game-1' } });
    rerender({ game: 'game-2' });
    await act(async () => old.resolve());
    expect(bind).toHaveBeenCalledTimes(2);
    expect(onBound).not.toHaveBeenCalled();
    expect(result.current.bindState).toBe('preparing');
    await act(async () => next.resolve());
    expect(result.current.bindState).toBe('ready');
    expect(onBound).toHaveBeenCalledTimes(1);
  });
});

describe('control frame filtering', () => {
  class MockSocket {
    static latest: MockSocket | null = null;
    onopen: (() => void) | null = null;
    onclose: (() => void) | null = null;
    onmessage: ((event: { data: string }) => void) | null = null;
    onerror = null;
    close() {}
    constructor() { MockSocket.latest = this; }
  }

  beforeEach(() => {
    MockSocket.latest = null;
    vi.stubGlobal('WebSocket', MockSocket);
    vi.spyOn(API, 'visionBind').mockResolvedValue(undefined);
    vi.spyOn(API, 'visionUnbind').mockResolvedValue(undefined);
  });
  afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

  it('does not append vision_status or pong to syncEvents and preserves syncEvents identity', async () => {
    const { result } = renderHook(() => useVisionSync(null));
    await act(async () => {});
    const eventsBefore = result.current.syncEvents;

    act(() => {
      MockSocket.latest?.onmessage?.({ data: JSON.stringify({ type: 'vision_status', data: { pose_locked: true } }) });
      MockSocket.latest?.onmessage?.({ data: JSON.stringify({ type: 'pong' }) });
    });

    expect(result.current.syncEvents).toBe(eventsBefore);
    expect(result.current.latestEvent).toBeNull();
  });
});
