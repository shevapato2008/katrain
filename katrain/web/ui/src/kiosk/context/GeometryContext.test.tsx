import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { GeometryAPI, type GeometryStatus } from '../../api/geometryApi';
import { GeometryProvider, useGeometry } from './GeometryContext';

const ready: GeometryStatus = { phase: 'ready', session_calibrated: true, last_valid: true,
  capabilities: { camera_ready: true, led_ready: true, geometry_ready: true, recognition_ready: true, model_ready: true } };
function Probe() {
  const { status, preflight } = useGeometry();
  return <><output>{status.phase}:{String(status.capabilities.model_ready)}</output>
    <button onClick={() => void preflight()}>检查</button></>;
}
afterEach(() => vi.restoreAllMocks());
describe('GeometryProvider preflight status', () => {
  it('applies the authoritative check response even when earlier status said ready', async () => {
    vi.spyOn(GeometryAPI, 'status').mockResolvedValue(ready);
    vi.spyOn(GeometryAPI, 'preflight').mockResolvedValue({ ready: false, reason: 'model_not_ready',
      status: { ...ready, phase: 'required', capabilities: { ...ready.capabilities, model_ready: false } } });
    render(<MemoryRouter><GeometryProvider><Probe /></GeometryProvider></MemoryRouter>);
    await screen.findByText('ready:true');
    fireEvent.click(screen.getByRole('button', { name: '检查' }));
    await waitFor(() => expect(screen.getByText('required:false')).toBeInTheDocument());
  });
});

describe('GeometryProvider deep equality & memoization', () => {
  it('preserves status and context value on identical nested responses and updates when progress or metrics change', async () => {
    const makeNested = (current: number, median: number): GeometryStatus => ({
      phase: 'flashing_corners',
      session_calibrated: false,
      last_valid: false,
      progress: { current, total: 4 },
      metrics: {
        inlier_count: current,
        rms_residual: 0.4,
        exposure: { median, clip_frac: 0.01, shadow_frac: 0.02 },
      },
      capabilities: { camera_ready: true, led_ready: true, geometry_ready: false },
    });

    const statusSpy = vi.spyOn(GeometryAPI, 'status').mockImplementation(async () => makeNested(1, 100));
    const observed: Array<ReturnType<typeof useGeometry>> = [];

    function SpyProbe() {
      const ctx = useGeometry();
      observed.push(ctx);
      return <output>{ctx.status.progress?.current}:{ctx.status.metrics?.exposure?.median}</output>;
    }

    render(
      <MemoryRouter>
        <GeometryProvider>
          <SpyProbe />
        </GeometryProvider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(observed.at(-1)?.loaded).toBe(true));

    const settled = observed.at(-1)!;
    const rendersBefore = observed.length;
    const callsBefore = statusSpy.mock.calls.length;

    await act(async () => {
      await settled.refresh();
    });
    expect(statusSpy).toHaveBeenCalledTimes(callsBefore + 1);
    expect(observed.length).toBe(rendersBefore);
    expect(observed.at(-1)).toBe(settled);
    expect(observed.at(-1)?.status).toBe(settled.status);

    statusSpy.mockResolvedValueOnce(makeNested(2, 100));
    await act(async () => {
      await settled.refresh();
    });
    expect(screen.getByText('2:100')).toBeInTheDocument();

    statusSpy.mockResolvedValueOnce(makeNested(2, 125));
    await act(async () => {
      await settled.refresh();
    });
    expect(screen.getByText('2:125')).toBeInTheDocument();
  });

  it('preserves previous state reference on error catch when led_ready is already null', async () => {
    const statusSpy = vi.spyOn(GeometryAPI, 'status').mockRejectedValueOnce(new Error('offline'));
    const observed: Array<ReturnType<typeof useGeometry>> = [];

    function ErrorProbe() {
      const ctx = useGeometry();
      observed.push(ctx);
      return <output>{String(ctx.status.capabilities.led_ready)}</output>;
    }

    render(
      <MemoryRouter>
        <GeometryProvider>
          <ErrorProbe />
        </GeometryProvider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(statusSpy).toHaveBeenCalledTimes(1));
    const settled = observed.at(-1)!;
    const rendersBefore = observed.length;
    expect(settled.status.capabilities.led_ready).toBeNull();

    statusSpy.mockRejectedValueOnce(new Error('still offline'));
    await act(async () => {
      await settled.refresh();
    });
    expect(observed.length).toBe(rendersBefore);
    expect(observed.at(-1)).toBe(settled);
  });
});
