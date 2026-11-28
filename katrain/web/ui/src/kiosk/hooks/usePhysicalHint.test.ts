import { act, renderHook } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { API } from '../../api';
import { usePhysicalReportHint } from './usePhysicalHint';

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it('requests only the selected visible saved position and dismisses its exact lease', () => {
  vi.useFakeTimers();
  const show = vi.spyOn(API, 'hintShow').mockImplementation(() => new Promise(() => {}));
  const dismiss = vi.spyOn(API, 'hintDismiss').mockResolvedValue({ ok: true });
  const { rerender, unmount } = renderHook(
    ({ enabled, turn }) => usePhysicalReportHint('personal', 30, turn, enabled, 'owner'),
    { initialProps: { enabled: false, turn: 5 } },
  );
  act(() => vi.advanceTimersByTime(150));
  expect(show).not.toHaveBeenCalled();

  rerender({ enabled: true, turn: 5 });
  act(() => vi.advanceTimersByTime(150));
  const first = show.mock.calls[0][0];
  expect(first).toMatchObject({ kind: 'personal', report_id: 30, move_number: 5 });

  rerender({ enabled: true, turn: 6 });
  expect(dismiss).toHaveBeenCalledWith(first.lease, 'owner');
  rerender({ enabled: true, turn: 7 });
  act(() => vi.advanceTimersByTime(150));
  const next = show.mock.calls[1][0];
  expect(next).toMatchObject({ kind: 'personal', report_id: 30, move_number: 7 });
  expect(next.lease.revision).toBeGreaterThan(first.lease.revision);

  unmount();
  expect(dismiss.mock.calls).toEqual([[first.lease, 'owner'], [next.lease, 'owner']]);
});
