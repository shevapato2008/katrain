import { act, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { API, type VisionStatusResponse } from '../../api';
import { VisionProvider, useVision } from './VisionContext';

const makeStatus = (overrides: Partial<VisionStatusResponse> = {}): VisionStatusResponse => ({
  enabled: true,
  camera_connected: true,
  pose_locked: true,
  sync_state: 'synced',
  bound_session_id: 'sess-1',
  recognition_ready: true,
  led_connected: true,
  reference_status: 'current',
  reference_reason: null,
  reference_target_node_id: 5,
  reference_target_revision: 3,
  reference_source_node_id: 4,
  reference_source_revision: 2,
  ...overrides,
});

describe('VisionProvider reference stability & polling', () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it('preserves visionStatus and context value references when polling returns equivalent data', async () => {
    const statusSpy = vi.spyOn(API, 'visionStatus').mockImplementation(async () => makeStatus());
    const observedContexts: Array<ReturnType<typeof useVision>> = [];

    function Probe() {
      const ctx = useVision();
      observedContexts.push(ctx);
      return <button type="button" onClick={() => void ctx.refreshStatus()}>poll</button>;
    }

    render(
      <VisionProvider>
        <Probe />
      </VisionProvider>,
    );

    await waitFor(() => expect(statusSpy).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(observedContexts.at(-1)?.loaded).toBe(true));

    const settledCtx = observedContexts.at(-1)!;
    const settledStatus = settledCtx.visionStatus;
    const rendersBefore = observedContexts.length;

    await act(async () => {
      await settledCtx.refreshStatus();
    });

    expect(statusSpy).toHaveBeenCalledTimes(2);
    expect(observedContexts.length).toBe(rendersBefore);
    expect(observedContexts.at(-1)).toBe(settledCtx);
    expect(observedContexts.at(-1)?.visionStatus).toBe(settledStatus);

    statusSpy.mockResolvedValueOnce(makeStatus({ pose_locked: false }));
    await act(async () => {
      await settledCtx.refreshStatus();
    });

    expect(observedContexts.length).toBeGreaterThan(rendersBefore);
    expect(observedContexts.at(-1)?.visionStatus).not.toBe(settledStatus);
    expect(observedContexts.at(-1)?.visionStatus.poseLocked).toBe(false);
  });

  it('preserves previous state reference in catch branch when ledConnected is already null', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const statusSpy = vi.spyOn(API, 'visionStatus').mockRejectedValueOnce(new Error('network down'));
    const observedStatuses: Array<ReturnType<typeof useVision>['visionStatus']> = [];

    function Probe() {
      const { visionStatus, refreshStatus } = useVision();
      observedStatuses.push(visionStatus);
      return (
        <button type="button" onClick={() => void refreshStatus()}>
          {String(visionStatus.ledConnected)}
        </button>
      );
    }

    render(
      <VisionProvider>
        <Probe />
      </VisionProvider>,
    );

    await waitFor(() => expect(statusSpy).toHaveBeenCalledTimes(1));
    const afterFirstFail = observedStatuses.at(-1)!;
    expect(afterFirstFail.ledConnected).toBeNull();
    const rendersAfterFirstFail = observedStatuses.length;

    statusSpy.mockRejectedValueOnce(new Error('still down'));
    await act(async () => {
      screen.getByRole('button').click();
    });
    expect(observedStatuses.length).toBe(rendersAfterFirstFail);

    statusSpy.mockResolvedValueOnce(makeStatus({ led_connected: true }));
    await act(async () => {
      screen.getByRole('button').click();
    });
    await waitFor(() => expect(screen.getByText('true')).toBeInTheDocument());

    statusSpy.mockRejectedValueOnce(new Error('drop led'));
    await act(async () => {
      screen.getByRole('button').click();
    });
    await waitFor(() => expect(screen.getByText('null')).toBeInTheDocument());
  });
});
