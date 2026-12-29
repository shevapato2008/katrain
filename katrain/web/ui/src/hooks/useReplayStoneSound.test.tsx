import { renderHook } from '@testing-library/react';
import { beforeEach, expect, it, vi } from 'vitest';
import { useReplayStoneSound } from './useReplayStoneSound';

const play = vi.hoisted(() => vi.fn());
vi.mock('./useSound', () => ({ useSound: () => ({ play }) }));
beforeEach(() => play.mockClear());

it('plays only for a selected cursor change with a stone, including backward navigation', () => {
  const props = { identity: 7, cursor: 0, move: undefined as string | undefined, ready: false, selected: false };
  const { rerender } = renderHook(p => useReplayStoneSound(p), { initialProps: props });
  rerender({ ...props, ready: true, cursor: 2, move: 'D4' }); // async SGF + analysis frontier
  expect(play).not.toHaveBeenCalled();
  rerender({ ...props, ready: true, selected: true, cursor: 1, move: 'Q16' });
  expect(play).toHaveBeenCalledExactlyOnceWith('stone');
  rerender({ ...props, ready: true, selected: true, cursor: 1, move: 'Q16' }); // theme/filter/update
  rerender({ ...props, ready: true, selected: true, cursor: 2, move: 'pass' });
  rerender({ ...props, ready: true, selected: true, cursor: 3, move: undefined });
  rerender({ ...props, ready: true, selected: true, cursor: 0, move: 'D4' });
  expect(play).toHaveBeenCalledTimes(1);
  rerender({ ...props, ready: true, selected: true, cursor: 4, move: 'K10' });
  expect(play).toHaveBeenCalledTimes(2);
  rerender({ ...props, identity: 8, ready: true, selected: true, cursor: 2, move: 'D4' });
  expect(play).toHaveBeenCalledTimes(2);
});

it('accepts match identities and rejects coordinates outside the displayed board', () => {
  const props = { identity: 'live-7' as string | number | null, cursor: 0, move: undefined as string | undefined, ready: true, selected: true, boardSize: 9 };
  const { rerender } = renderHook(p => useReplayStoneSound(p), { initialProps: props });
  rerender({ ...props, cursor: 1, move: 'Q16' });
  rerender({ ...props, cursor: 2, move: 'I4' });
  rerender({ ...props, cursor: 3, move: 'A0' });
  expect(play).not.toHaveBeenCalled();
  rerender({ ...props, cursor: 4, move: 'J9' });
  expect(play).toHaveBeenCalledExactlyOnceWith('stone');
  rerender({ ...props, cursor: 5, move: 'D4', selected: false });
  rerender({ ...props, cursor: 6, move: 'D4', ready: false });
  rerender({ ...props, cursor: 6, move: 'D4', ready: true });
  rerender({ ...props, identity: 'live-8', cursor: 7, move: 'D4' });
  expect(play).toHaveBeenCalledTimes(1);
});

it('suppresses duplicate replay sound when suppressCursorRef matches and clears stale cursors safely', () => {
  const suppressCursorRef = { current: null as number | null };
  const base = {
    identity: 'report:1' as string | number | null,
    cursor: 0,
    move: undefined as string | undefined,
    ready: true,
    selected: true,
    suppressCursorRef,
  };
  const { rerender } = renderHook((p) => useReplayStoneSound(p), { initialProps: base });

  // Matching cursor suppresses duplicate play and consumes the ref.
  suppressCursorRef.current = 1;
  rerender({ ...base, cursor: 1, move: 'Q16' });
  expect(play).not.toHaveBeenCalled();
  expect(suppressCursorRef.current).toBeNull();

  // Subsequent manual move plays normally.
  rerender({ ...base, cursor: 2, move: 'D4' });
  expect(play).toHaveBeenCalledExactlyOnceWith('stone');

  // Unrelated render at the same cursor does NOT wipe suppressCursorRef prematurely.
  suppressCursorRef.current = 3;
  rerender({ ...base, cursor: 2, move: 'D4' });
  expect(suppressCursorRef.current).toBe(3);

  // A cursor change that does NOT match clears stale suppressCursorRef and plays normally.
  rerender({ ...base, cursor: 4, move: 'Q4' });
  expect(suppressCursorRef.current).toBeNull();
  expect(play).toHaveBeenCalledTimes(2);

  // !ready and identity changes also clear suppressCursorRef.
  suppressCursorRef.current = 5;
  rerender({ ...base, cursor: 4, ready: false });
  expect(suppressCursorRef.current).toBeNull();

  rerender({ ...base, cursor: 4, ready: true });
  suppressCursorRef.current = 6;
  rerender({ ...base, identity: 'report:2', cursor: 6, move: 'D16', ready: true });
  expect(suppressCursorRef.current).toBeNull();
});
