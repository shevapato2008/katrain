import { describe, expect, it, vi, afterEach } from 'vitest';
import { GeometryAPI } from './geometryApi';

describe('GeometryAPI', () => {
  afterEach(() => vi.restoreAllMocks());

  it.each([true, false, null])('preserves Board A=%s in the no-camera legacy status branch', async (ledReady) => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({
      locked: false, capabilities: { led_ready: ledReady },
    }), { status: 200 }));
    const status = await GeometryAPI.status();
    expect(status.phase).toBe('disabled');
    expect(status.capabilities.led_ready).toBe(ledReady);
  });

  it('starts automatic LED calibration with empty-board confirmation', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ phase: 'waiting_empty' }), { status: 202 }),
    );

    await GeometryAPI.calibrate('auto');

    expect(fetchMock).toHaveBeenCalledWith('/api/v1/geometry/calibrate', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ trigger: 'auto', empty_confirmed: true }),
    }));
  });

  it('loads the current camera-space geometry layout', async () => {
    const layout = {
      revision: 3,
      phase: 'ready',
      stale: false,
      frame: { width: 1920, height: 1080 },
      out_size: 950,
      corners: [],
      points: [],
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(layout), { status: 200 }),
    );

    await expect(GeometryAPI.layout()).resolves.toEqual(layout);
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/geometry/layout');
  });

  it('confirms reuse of the existing geometry for this session', async () => {
    const ready = {
      phase: 'ready',
      session_calibrated: true,
      last_valid: true,
      capabilities: { camera_ready: true, led_ready: true, geometry_ready: true },
    };
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify(ready), { status: 200 }),
    );

    await expect(GeometryAPI.confirmExisting()).resolves.toEqual(ready);
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/geometry/confirm-existing', { method: 'POST' });
  });

  it('relocate 失败时把后端的 detail 带进错误信息(屏上靠它分辨「找不到外框」)', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ detail: 'no_board_detected' }), { status: 400 }),
    );
    await expect(GeometryAPI.relocate()).rejects.toThrow(/400: no_board_detected/);
  });

  it('relocate 成功时回状态', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ phase: 'ready' }), { status: 200 }),
    );
    await expect(GeometryAPI.relocate()).resolves.toMatchObject({ phase: 'ready' });
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/geometry/relocate', { method: 'POST' });
  });

  it('requests a lighting recheck without restarting calibration', async () => {
    const fetchMock = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ phase: 'lighting_rechecking' }), { status: 202 }),
    );
    await expect(GeometryAPI.recheckLighting()).resolves.toMatchObject({ phase: 'lighting_rechecking' });
    expect(fetchMock).toHaveBeenCalledWith('/api/v1/geometry/recheck-lighting', { method: 'POST' });
  });

  it('aborts and rejects GeometryAPI.cancel when the request exceeds its bounded timeout', async () => {
    vi.useFakeTimers();
    let capturedSignal: AbortSignal | undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => {
      capturedSignal = init?.signal as AbortSignal | undefined;
      return new Promise(() => {});
    });
    try {
      const promise = GeometryAPI.cancel();
      const caught = promise.catch((err: unknown) => err);
      await vi.advanceTimersByTimeAsync(10_000);
      const err = await caught;
      expect(err).toBeInstanceOf(Error);
      expect(capturedSignal?.aborted).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });
});
