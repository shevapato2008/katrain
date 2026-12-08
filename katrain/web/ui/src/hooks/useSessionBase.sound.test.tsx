// 研究屏走的是这个 hook(useResearchSession → useSessionBase),不是 useGameSession ——
// 所以设置屏「落子音效」关掉之后,这里也得不响。桩的写法照搬 useGameSession.sound.test.tsx。
import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { GameState } from '../api';
import { API } from '../api';
import { resetSoundEngineForTests } from '../utils/soundEngine';
import { useSessionBase } from './useSessionBase';

vi.mock('../api', async (importOriginal) => ({ ...(await importOriginal<typeof import('../api')>()), API: { getState: vi.fn() } }));

const state = () => ({ game_id: 'g1', current_node_id: 1 }) as GameState;

const sockets: MockWebSocket[] = [];
class MockWebSocket {
  static OPEN = 1;
  readyState = MockWebSocket.OPEN;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onclose: ((event: { code: number; reason: string; wasClean: boolean }) => void) | null = null;
  close = vi.fn();
  send = vi.fn();
  constructor(readonly url: string) { sockets.push(this); }
}

const played: Array<{ file: string; volume: number }> = [];
class MockAudio {
  currentTime = 0;
  volume = 1;
  constructor(readonly src: string) {}
  play = vi.fn(() => {
    played.push({ file: this.src.split('/').at(-1) ?? this.src, volume: this.volume });
    return Promise.resolve();
  });
}

const connect = async () => {
  const hook = renderHook(() => useSessionBase({ token: 'token' }));
  act(() => hook.result.current.setSessionId('session-1'));
  await waitFor(() => expect(sockets).toHaveLength(1));
  return sockets[0];
};

const sendStone = (socket: MockWebSocket) => {
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: 'sound', data: { sound: 'stone' } }) } as MessageEvent));
};

describe('useSessionBase 的落子声认「落子音效」开关', () => {
  beforeEach(() => {
    resetSoundEngineForTests();
    vi.clearAllMocks();
    sockets.length = 0;
    played.length = 0;
    localStorage.removeItem('kiosk_audio_sfx');
    vi.mocked(API.getState).mockResolvedValue({ session_id: 'session-1', state: state() } as never);
    vi.stubGlobal('WebSocket', MockWebSocket);
    vi.stubGlobal('Audio', MockAudio);
  });
  afterEach(() => {
    resetSoundEngineForTests();
    vi.unstubAllGlobals();
    localStorage.removeItem('kiosk_audio_sfx');
  });

  it('关掉之后不响', async () => {
    localStorage.setItem('kiosk_audio_sfx', 'false');
    sendStone(await connect());
    expect(played).toEqual([]);
  });

  it('从没设置过(缺键)时照响 —— 出厂是开的,galaxy 从不写这把键', async () => {
    sendStone(await connect());
    expect(played).toEqual([{ file: 'stone.wav', volume: 0.5 }]);
  });

  it('连续落子走共享引擎且在 Web Audio 就绪时直接走预解码缓冲', async () => {
    const socket = await connect();
    sendStone(socket);
    sendStone(socket);
    expect(played).toEqual([
      { file: 'stone.wav', volume: 0.5 },
      { file: 'stone.wav', volume: 0.5 },
    ]);

    resetSoundEngineForTests();
    const sources: Array<{ start: ReturnType<typeof vi.fn>; connect: ReturnType<typeof vi.fn>; buffer: unknown; onended: (() => void) | null }> = [];
    const ctx = {
      state: 'running' as AudioContextState,
      destination: {},
      resume: vi.fn(async () => {}),
      decodeAudioData: vi.fn(async () => ({ decoded: true }) as unknown as AudioBuffer),
      createBufferSource: vi.fn(() => {
        const s = { buffer: null, onended: null, connect: vi.fn(), disconnect: vi.fn(), start: vi.fn(), stop: vi.fn() };
        sources.push(s);
        return s as unknown as AudioBufferSourceNode;
      }),
      createGain: vi.fn(() => ({ gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }) as unknown as GainNode),
    };
    const fetchMock = vi.fn(async () => ({ ok: true, arrayBuffer: async () => new ArrayBuffer(4) }));
    const audioFail = vi.fn(() => { throw new Error('HTMLAudio should not be used'); });
    vi.stubGlobal('AudioContext', vi.fn(function FakeAudioContextCtor() { return ctx; }));
    vi.stubGlobal('fetch', fetchMock);
    vi.stubGlobal('Audio', audioFail);

    const socket2 = await connect();
    await waitFor(() => expect(ctx.decodeAudioData).toHaveBeenCalledTimes(6));
    act(() => socket2.onmessage?.({ data: JSON.stringify({ type: 'sound', data: { sound: 'stone1' } }) } as MessageEvent));
    expect(sources).toHaveLength(1);
    expect(sources[0].start).toHaveBeenCalledWith(0);
    expect(audioFail).not.toHaveBeenCalled();
  });
});


describe('verified spectator membership metadata', () => {
  beforeEach(() => {
    resetSoundEngineForTests();
    vi.clearAllMocks(); sockets.length = 0;
    vi.mocked(API.getState).mockResolvedValue({ session_id: 'session-1', state: state() } as never);
    vi.stubGlobal('WebSocket', MockWebSocket);
  });
  afterEach(() => {
    resetSoundEngineForTests();
    vi.unstubAllGlobals();
  });
  it('keeps the legacy raw sockets count and the additive verified field independently', async () => {
    const hook = renderHook(() => useSessionBase({ token: 'token' }));
    act(() => hook.result.current.setSessionId('session-1'));
    await waitFor(() => expect(sockets).toHaveLength(1));
    act(() => sockets[0].onmessage?.({ data: JSON.stringify({ type: 'spectator_count', count: 8, spectator_count: 2 }) } as MessageEvent));
    expect(hook.result.current.gameState).toMatchObject({ sockets_count: 8, spectator_count: 2 });
    act(() => sockets[0].onmessage?.({ data: JSON.stringify({ type: 'spectator_count', count: 9 }) } as MessageEvent));
    expect(hook.result.current.gameState?.sockets_count).toBe(9);
    expect(hook.result.current.gameState?.spectator_count).toBeUndefined();
  });
});
