import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { BaipuMoveRow } from '../pages/BaipuSessionPage';

describe('BaipuMoveRow memoization', () => {
  afterEach(() => cleanup());
  beforeEach(() => vi.restoreAllMocks());

  it('skips re-rendering unchanged rows when move cursor advances', () => {
    const nowRef = { current: null };
    const row1 = { n: 1, b: 'Q16', w: 'D4', bAt: 0, wAt: 1 };
    const row2 = { n: 2, b: 'D16', w: 'Q4', bAt: 2, wAt: 3 };
    const row3 = { n: 3, b: 'C6', w: 'R14', bAt: 4, wAt: 5 };

    const { rerender } = render(
      <div>
        <BaipuMoveRow row={row1} k={1} nowRef={nowRef} passLabel="虚手" />
        <BaipuMoveRow row={row2} k={1} nowRef={nowRef} passLabel="虚手" />
        <BaipuMoveRow row={row3} k={1} nowRef={nowRef} passLabel="虚手" />
      </div>,
    );

    const row3NodeBefore = screen.getByText('C6');
    expect(row3NodeBefore).toHaveStyle({ opacity: '0.35' });
    expect(screen.getByText('Q16')).toHaveClass('now');

    rerender(
      <div>
        <BaipuMoveRow row={row1} k={2} nowRef={nowRef} passLabel="虚手" />
        <BaipuMoveRow row={row2} k={2} nowRef={nowRef} passLabel="虚手" />
        <BaipuMoveRow row={row3} k={2} nowRef={nowRef} passLabel="虚手" />
      </div>,
    );

    expect(screen.getByText('D4')).toHaveClass('now');
    expect(screen.getByText('Q16')).not.toHaveClass('now');
    // Unchanged row3 keeps the exact same DOM node without mutating/recomputing
    expect(screen.getByText('C6')).toBe(row3NodeBefore);
  });

  it('memo comparator returns true when both cells stay strictly in the same state (past/now/future)', async () => {
    const mod = await import('../pages/BaipuSessionPage');
    const row = { n: 10, b: 'K10', w: 'L11', bAt: 18, wAt: 19 };
    const nowRef = { current: null };
    // Neither k=1 nor k=2 touches move 18 or 19 (both remain future).
    expect(mod.areBaipuMoveRowPropsEqual(
      { row, k: 1, nowRef, passLabel: '虚手' },
      { row, k: 2, nowRef, passLabel: '虚手' },
    )).toBe(true);
    // Once cursor reaches move 18 (k: 18 -> 19), cell b transitions future -> now -> MUST re-render.
    expect(mod.areBaipuMoveRowPropsEqual(
      { row, k: 18, nowRef, passLabel: '虚手' },
      { row, k: 19, nowRef, passLabel: '虚手' },
    )).toBe(false);
    // Once past (both < k): k=25 -> k=26 stays strictly in past -> skips re-render.
    expect(mod.areBaipuMoveRowPropsEqual(
      { row, k: 25, nowRef, passLabel: '虚手' },
      { row, k: 26, nowRef, passLabel: '虚手' },
    )).toBe(true);
  });
});
