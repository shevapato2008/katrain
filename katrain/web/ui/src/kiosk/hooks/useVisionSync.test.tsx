import { act, renderHook } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { useVisionSync } from './useVisionSync';
vi.mock('../../api', () => ({ API: { visionBind: vi.fn().mockResolvedValue(undefined), visionUnbind: vi.fn().mockResolvedValue(undefined) } }));
vi.mock('../../utils/websocketUrl', () => ({ websocketUrl: (path: string) => path }));
class Socket {
  static instances: Socket[] = [];
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  onerror = null;
  close = vi.fn();
  constructor() { Socket.instances.push(this); }
}
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); Socket.instances = []; });
it('reconnects, preserves sequence, and cancels old socket handlers and timers', async () => {
  vi.useFakeTimers(); vi.stubGlobal('WebSocket', Socket);
  const { result, rerender, unmount } = renderHook(({ session }) => useVisionSync(session), { initialProps: { session: 'a' } });
  await act(async () => {});
  const first = Socket.instances[0];
  act(() => { first.onopen?.(); first.onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: {} }) }); });
  expect(result.current.connected).toBe(true);
  expect(result.current.latestEvent?.seq).toBe(0);
  act(() => first.onclose?.());
  expect(result.current.connected).toBe(false);
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(Socket.instances).toHaveLength(2);
  const second = Socket.instances[1];
  act(() => { second.onopen?.(); second.onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: {} }) }); });
  expect(result.current.latestEvent?.seq).toBe(1);
  act(() => second.onclose?.());
  rerender({ session: 'b' }); await act(async () => {});
  expect(second.onmessage).toBeNull();
  expect(result.current.connected).toBe(false);
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(Socket.instances).toHaveLength(3);
  const third = Socket.instances[2];
  act(() => third.onclose?.()); unmount();
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(Socket.instances).toHaveLength(3);
  expect(third.onclose).toBeNull();
});
it('drops the previous game pending events before rebinding a new game in the same session', async () => {
  vi.stubGlobal('WebSocket', Socket);
  const {result, rerender} = renderHook(({game}) => useVisionSync('a', undefined, game), {initialProps:{game:'one'}});
  await act(async () => {});
  act(() => Socket.instances[0].onmessage?.({data:JSON.stringify({type:'move_pending',data:{}})}));
  expect(result.current.latestEvent?.type).toBe('move_pending');
  rerender({game:'two'});
  await act(async () => {});
  expect(result.current.latestEvent).toBeNull();
  expect(result.current.syncEvents).toEqual([]);
});
it('ignores a previous game event delayed until after the same-session rebind', async () => {
  vi.stubGlobal('WebSocket', Socket);
  const {result, rerender} = renderHook(({game}) => useVisionSync('a', undefined, game), {initialProps:{game:'one'}});
  await act(async () => {});
  rerender({game:'two'});
  await act(async () => {});
  act(() => Socket.instances[0].onmessage?.({data:JSON.stringify({type:'move_pending',data:{},session_id:'a',game_id:'one'})}));
  expect(result.current.latestEvent).toBeNull();
  act(() => Socket.instances[0].onmessage?.({data:JSON.stringify({type:'move_pending',data:{},session_id:'a',game_id:'two'})}));
  expect(result.current.latestEvent?.type).toBe('move_pending');
});
it.each([null, 'a'])('routes sessionless monitor events only to a sessionless consumer (%s)', async (sessionId) => {
  vi.stubGlobal('WebSocket', Socket);
  const {result} = renderHook(() => useVisionSync(sessionId));
  await act(async () => {});
  act(() => Socket.instances[0].onmessage?.({data:JSON.stringify({type:'move_pending',data:{},sessionless:true})}));
  expect(result.current.latestEvent?.type ?? null).toBe(sessionId === null ? 'move_pending' : null);
});
it('receives move_conflict metadata and clears it on game replacement', async () => {
  vi.stubGlobal('WebSocket', Socket);
  const { result, rerender } = renderHook(({ game }) => useVisionSync('a', undefined, game), { initialProps: { game: 'one' } });
  await act(async () => {});
  const payload = {
    conflict_id: 'cf-9',
    candidates: [[8, 4, 1], [2, 13, 1]],
    color: 1,
    expected_node_id: 12,
    binding_epoch: 3,
    expected_revision: 8,
    observation_seq: 55,
  };
  act(() => Socket.instances[0].onmessage?.({
    data: JSON.stringify({ type: 'move_conflict', data: payload, session_id: 'a', game_id: 'one' }),
  }));
  expect(result.current.latestEvent?.type).toBe('move_conflict');
  expect(result.current.latestEvent?.data).toEqual(payload);
  rerender({ game: 'two' });
  await act(async () => {});
  expect(result.current.latestEvent).toBeNull();
});

it('ignores vision_status and pong control frames without mutating syncEvents or latestEvent', async () => {
  vi.stubGlobal('WebSocket', Socket);
  const { result } = renderHook(() => useVisionSync('a'));
  await act(async () => {});
  const initialEvents = result.current.syncEvents;

  act(() => {
    Socket.instances[0].onmessage?.({
      data: JSON.stringify({
        type: 'vision_status',
        data: { camera_connected: true, pose_locked: true, sync_state: 'synced' },
      }),
    });
    Socket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'pong' }) });
  });

  expect(result.current.latestEvent).toBeNull();
  expect(result.current.syncEvents).toBe(initialEvents);
  expect(result.current.syncEvents).toEqual([]);

  act(() => {
    Socket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_pending', data: { row: 3, col: 3 } }) });
  });
  expect(result.current.latestEvent?.type).toBe('move_pending');
  expect(result.current.latestEvent?.seq).toBe(0);
  const afterReal = result.current.syncEvents;

  act(() => {
    Socket.instances[0].onmessage?.({
      data: JSON.stringify({
        type: 'vision_status',
        data: { camera_connected: true, pose_locked: true, sync_state: 'synced' },
      }),
    });
    Socket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'pong' }) });
  });

  expect(result.current.syncEvents).toBe(afterReal);
  expect(result.current.latestEvent?.seq).toBe(0);

  act(() => {
    Socket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: {} }) });
  });
  expect(result.current.latestEvent?.seq).toBe(1);
});
