import { afterEach, describe, expect, it, vi } from 'vitest';
import { API } from './api';

describe('API.timeout request binding', () => {
  afterEach(() => vi.restoreAllMocks());

  it('posts the expected game, node and color on the cookie-only path', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }));
    const binding = { expected_game_id: 'g', expected_node_id: 5, color: 'B' as const };
    await API.timeout('s', undefined, binding);
    expect(fetchMock).toHaveBeenCalledWith('/api/timeout', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ session_id: 's', ...binding }),
    }));
  });

  it('keeps the legacy request body when no binding is provided', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('{}', { status: 200 }));
    await API.timeout('s');
    expect(fetchMock).toHaveBeenCalledWith('/api/timeout', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ session_id: 's' }),
    }));
  });

  it('bounds readyLocalGame and requestCount with an AbortSignal timeout', async () => {
    vi.useFakeTimers();
    const signals: Array<AbortSignal | undefined> = [];
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      signals.push(init?.signal as AbortSignal | undefined);
      return new Promise(() => {});
    });
    try {
      const readyCaught = API.readyLocalGame('s', 'g', 'screen').catch((e: unknown) => e);
      const countCaught = API.requestCount('s').catch((e: unknown) => e);
      await vi.advanceTimersByTimeAsync(15_000);
      expect(await readyCaught).toBeInstanceOf(Error);
      expect(await countCaught).toBeInstanceOf(Error);
      expect(signals).toHaveLength(2);
      expect(signals[0]?.aborted).toBe(true);
      expect(signals[1]?.aborted).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });
});
