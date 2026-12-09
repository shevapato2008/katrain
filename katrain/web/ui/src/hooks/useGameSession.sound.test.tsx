import React from 'react';
import { act, render, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { GameState } from '../api';
import { API } from '../api';
import Board from '../components/Board';
import { writeAudioPref } from '../utils/audioPrefs';
import { resetSoundEngineForTests } from '../utils/soundEngine';
import { useGameSession } from './useGameSession';

vi.mock('../api', () => ({
  API: { getState: vi.fn() },
}));

const state = (currentNodeId: number, gameId = 'game-1') => ({
  game_id: gameId,
  current_node_id: currentNodeId,
}) as GameState;

const sockets: MockWebSocket[] = [];
class MockWebSocket {
  static OPEN = 1;
  readyState = MockWebSocket.OPEN;
  onmessage: ((event: MessageEvent) => void) | null = null;
  onopen: (() => void) | null = null;
  onclose: ((event: { code: number; reason: string; wasClean: boolean }) => void) | null = null;
  close = vi.fn();
  send = vi.fn();
  constructor(readonly url: string) { sockets.push(this); }
}

const played: string[] = [];
const playedVolumes: number[] = [];
class MockAudio {
  currentTime = 0;
  volume = 1;
  constructor(readonly src: string) {}
  play = vi.fn(() => {
    played.push(this.src.split('/').at(-1) ?? this.src);
    playedVolumes.push(this.volume);
    return Promise.resolve();
  });
}

let nextRafId = 1;
let rafCallbacks = new Map<number, FrameRequestCallback>();
const requestAnimationFrameMock = vi.fn((callback: FrameRequestCallback) => {
  const id = nextRafId++;
  rafCallbacks.set(id, callback);
  return id;
});
const cancelAnimationFrameMock = vi.fn((id: number) => {
  rafCallbacks.delete(id);
});

const runNextRaf = () => {
  const next = rafCallbacks.entries().next().value as [number, FrameRequestCallback] | undefined;
  expect(next).toBeTruthy();
  const [id, callback] = next!;
  rafCallbacks.delete(id);
  act(() => callback(0));
};

const send = (socket: MockWebSocket, message: unknown) => {
  act(() => socket.onmessage?.({ data: JSON.stringify(message) } as MessageEvent));
};

const sendState = (socket: MockWebSocket, currentNodeId: number, gameId = 'game-1') => {
  send(socket, { type: 'game_update', state: state(currentNodeId, gameId) });
};

const sendSound = (socket: MockWebSocket, sound: string, afterNodeId?: number) => {
  send(socket, {
    type: 'sound',
    data: afterNodeId === undefined ? { sound } : { sound, after_node_id: afterNodeId },
  });
};

const connect = async (sessionId = 'session-1', deferMoveSoundUntilPaint = false) => {
  const hook = renderHook(() => useGameSession({ token: 'token', deferMoveSoundUntilPaint }));
  act(() => hook.result.current.setSessionId(sessionId));
  await waitFor(() => expect(sockets).toHaveLength(1));
  return { ...hook, socket: sockets[0] };
};

describe('useGameSession sound synchronization', () => {
  beforeEach(() => {
    resetSoundEngineForTests();
    vi.clearAllMocks();
    sockets.length = 0;
    played.length = 0;
    playedVolumes.length = 0;
    nextRafId = 1;
    rafCallbacks = new Map();
    localStorage.removeItem('kiosk_audio_sfx');
    localStorage.removeItem('kioskPlaySound');
    vi.mocked(API.getState).mockResolvedValue({ session_id: 'session-1', state: state(11) });
    vi.stubGlobal('WebSocket', MockWebSocket);
    vi.stubGlobal('Audio', MockAudio);
    vi.stubGlobal('requestAnimationFrame', requestAnimationFrameMock);
    vi.stubGlobal('cancelAnimationFrame', cancelAnimationFrameMock);
  });

  afterEach(() => {
    resetSoundEngineForTests();
    vi.unstubAllGlobals();
  });

  it('holds a node-associated sound until the matching state commits and two frames paint', async () => {
    const { socket } = await connect();

    sendSound(socket, 'stone1', 12);
    expect(played).toEqual([]);
    expect(requestAnimationFrameMock).not.toHaveBeenCalled();

    sendState(socket, 12);
    expect(played).toEqual([]);
    expect(requestAnimationFrameMock).toHaveBeenCalledTimes(1);
    runNextRaf();
    expect(played).toEqual([]);
    expect(requestAnimationFrameMock).toHaveBeenCalledTimes(2);
    runNextRaf();
    expect(played).toEqual(['stone1.wav']);
    expect(playedVolumes).toEqual([0.5]);
  });

  it('uses the same two-frame delay when the matching state arrives before the sound', async () => {
    const { socket } = await connect();

    sendState(socket, 12);
    sendSound(socket, 'capturing', 12);
    expect(played).toEqual([]);

    runNextRaf();
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual(['capturing.wav']);
  });

  it('in strict mode waits for a presentation frame after the matching canvas draw', async () => {
    const hook = await connect('session-1', true);

    sendSound(hook.socket, 'stone1', 12);
    sendState(hook.socket, 12);
    expect(requestAnimationFrameMock).not.toHaveBeenCalled();

    act(() => hook.result.current.acknowledgePaintedNode(12));
    expect(requestAnimationFrameMock).toHaveBeenCalledTimes(1);
    expect(played).toEqual([]);
    runNextRaf();
    // RAF runs before paint: this first frame is only the browser's opportunity
    // to present the canvas drawing acknowledged above.
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual(['stone1.wav']);
    expect(playedVolumes).toEqual([0.5]);
  });

  it('in strict mode accepts a matching board paint before the sound arrives', async () => {
    const hook = await connect('session-1', true);

    sendState(hook.socket, 12);
    act(() => hook.result.current.acknowledgePaintedNode(12));
    expect(requestAnimationFrameMock).not.toHaveBeenCalled();

    sendSound(hook.socket, 'capturing', 12);
    expect(requestAnimationFrameMock).toHaveBeenCalledTimes(1);
    runNextRaf();
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual(['capturing.wav']);
  });

  it('in strict mode ignores a mismatched board paint without replacing the matching paint', async () => {
    const hook = await connect('session-1', true);

    sendState(hook.socket, 12);
    act(() => hook.result.current.acknowledgePaintedNode(12));
    act(() => hook.result.current.acknowledgePaintedNode(11));
    sendSound(hook.socket, 'stone1', 12);
    runNextRaf();
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual(['stone1.wav']);
    expect(playedVolumes).toEqual([0.5]);
  });

  it('in strict mode drops scheduled stale audio when a newer painted node arrives', async () => {
    const hook = await connect('session-1', true);
    sendState(hook.socket, 12);
    act(() => hook.result.current.acknowledgePaintedNode(12));
    sendSound(hook.socket, 'stone1', 12);

    sendState(hook.socket, 13);
    act(() => hook.result.current.acknowledgePaintedNode(13));
    sendSound(hook.socket, 'capturing', 13);

    runNextRaf();
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual(['capturing.wav']);
  });

  it('in strict mode drops audio when the node changes between draw and presentation', async () => {
    const hook = await connect('session-1', true);
    sendState(hook.socket, 12);
    act(() => hook.result.current.acknowledgePaintedNode(12));
    sendSound(hook.socket, 'stone1', 12);
    runNextRaf();

    sendState(hook.socket, 13);
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual([]);
    expect(rafCallbacks).toHaveLength(0);
  });

  it('preserves FIFO order for node-associated sounds', async () => {
    const { socket } = await connect();

    sendSound(socket, 'stone1', 12);
    sendSound(socket, 'capturing', 13);
    sendState(socket, 12);
    runNextRaf();
    runNextRaf();
    expect(played).toEqual(['stone1.wav']);

    sendState(socket, 13);
    runNextRaf();
    runNextRaf();
    expect(played).toEqual(['stone1.wav', 'capturing.wav']);
  });

  it('drops a stale sound if the committed node advances between the two paint frames', async () => {
    const { socket } = await connect();
    sendState(socket, 12);
    sendSound(socket, 'stone1', 12);
    runNextRaf();

    sendState(socket, 13);
    sendSound(socket, 'capturing', 13);
    runNextRaf();

    expect(played).toEqual([]);
    runNextRaf();
    runNextRaf();
    expect(played).toEqual(['capturing.wav']);
  });

  it('skips an unbroadcast node sound when a later queued sound matches the committed state', async () => {
    const { socket } = await connect();
    sendSound(socket, 'stone1', 12);

    sendState(socket, 13);
    sendSound(socket, 'capturing', 13);

    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual([]);
    runNextRaf();
    expect(played).toEqual(['capturing.wav']);
  });

  it('plays legacy sounds without after_node_id immediately', async () => {
    const { socket } = await connect();

    sendSound(socket, 'stone1');

    expect(played).toEqual(['stone1.wav']);
    expect(requestAnimationFrameMock).not.toHaveBeenCalled();
  });

  it('cancels scheduled playback when the session changes', async () => {
    const hook = await connect();
    sendState(hook.socket, 12);
    sendSound(hook.socket, 'stone1', 12);
    expect(rafCallbacks).toHaveLength(1);

    act(() => hook.result.current.setSessionId('session-2'));

    expect(cancelAnimationFrameMock).toHaveBeenCalled();
    expect(rafCallbacks).toHaveLength(0);
    expect(played).toEqual([]);
  });

  it('cancels strict-mode playback when the session changes', async () => {
    const hook = await connect('session-1', true);
    sendState(hook.socket, 12);
    act(() => hook.result.current.acknowledgePaintedNode(12));
    sendSound(hook.socket, 'stone1', 12);
    expect(rafCallbacks).toHaveLength(1);

    act(() => hook.result.current.setSessionId('session-2'));

    expect(cancelAnimationFrameMock).toHaveBeenCalled();
    expect(rafCallbacks).toHaveLength(0);
    expect(played).toEqual([]);
  });

  it('cancels scheduled playback when the game changes', async () => {
    const { socket } = await connect();
    sendState(socket, 12);
    sendSound(socket, 'stone1', 12);
    expect(rafCallbacks).toHaveLength(1);

    sendState(socket, 12, 'game-2');

    expect(cancelAnimationFrameMock).toHaveBeenCalled();
    expect(rafCallbacks).toHaveLength(0);
    expect(played).toEqual([]);
  });

  it('cancels scheduled playback when the socket closes', async () => {
    const { socket } = await connect();
    sendState(socket, 12);
    sendSound(socket, 'stone1', 12);
    expect(rafCallbacks).toHaveLength(1);

    act(() => socket.onclose?.({ code: 1000, reason: '', wasClean: true }));

    expect(cancelAnimationFrameMock).toHaveBeenCalled();
    expect(rafCallbacks).toHaveLength(0);
    expect(played).toEqual([]);
  });

  it('cancels scheduled playback on unmount', async () => {
    const hook = await connect();
    sendState(hook.socket, 12);
    sendSound(hook.socket, 'stone1', 12);
    expect(rafCallbacks).toHaveLength(1);

    hook.unmount();

    expect(cancelAnimationFrameMock).toHaveBeenCalled();
    expect(rafCallbacks).toHaveLength(0);
    expect(played).toEqual([]);
  });

  it('ignores a previous session getState result that resolves after cleanup', async () => {
    let resolveOld!: (value: { session_id: string; state: GameState }) => void;
    vi.mocked(API.getState)
      .mockImplementationOnce(() => new Promise(resolve => { resolveOld = resolve; }))
      .mockResolvedValueOnce({ session_id: 'session-2', state: state(22, 'game-2') });
    const hook = renderHook(() => useGameSession({ token: 'token' }));
    act(() => hook.result.current.setSessionId('session-1'));
    await waitFor(() => expect(API.getState).toHaveBeenCalledTimes(1));

    act(() => hook.result.current.setSessionId('session-2'));
    await waitFor(() => expect(sockets).toHaveLength(1));
    expect(sockets[0].url).toContain('/ws/session-2');
    expect(hook.result.current.gameState?.game_id).toBe('game-2');

    await act(async () => {
      resolveOld({ session_id: 'session-1', state: state(12, 'game-1') });
      await Promise.resolve();
    });

    expect(sockets).toHaveLength(1);
    expect(hook.result.current.gameState?.game_id).toBe('game-2');
  });

  it('honors the shared sound-effect preference for legacy sounds', async () => {
    writeAudioPref('sfx', false);
    const { socket } = await connect();
    sendSound(socket, 'stone1');
    expect(played).toEqual([]);
  });

  it('ignores the retired kioskPlaySound key', async () => {
    writeAudioPref('sfx', true);
    localStorage.setItem('kioskPlaySound', '0');
    const { socket } = await connect();
    sendSound(socket, 'stone1');
    expect(played).toEqual(['stone1.wav']);
  });

  it('plays consecutive after_node_id stone sounds within 300ms without dropping the instant reply', async () => {
    let fakeNow = 1_000;
    const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => fakeNow);
    const { socket } = await connect();

    sendState(socket, 12);
    sendSound(socket, 'stone1', 12);
    runNextRaf();
    runNextRaf();
    expect(played).toEqual(['stone1.wav']);

    // Instant AI reply 50ms later with the same sound name on the next node must NOT be swallowed.
    fakeNow += 50;
    sendState(socket, 13);
    sendSound(socket, 'stone1', 13);
    runNextRaf();
    runNextRaf();
    expect(played).toEqual(['stone1.wav', 'stone1.wav']);

    // Legacy un-node-associated sounds still dedup within 300ms.
    fakeNow += 50;
    sendSound(socket, 'stone1');
    expect(played).toEqual(['stone1.wav', 'stone1.wav', 'stone1.wav']);
    fakeNow += 50;
    sendSound(socket, 'stone1');
    expect(played).toEqual(['stone1.wav', 'stone1.wav', 'stone1.wav']);

    nowSpy.mockRestore();
  });

  it('uses Web Audio pre-decoded buffers after 2x rAF when AudioContext is running', async () => {
    const sources: Array<{ buffer: unknown; connect: ReturnType<typeof vi.fn>; start: ReturnType<typeof vi.fn>; onended: (() => void) | null }> = [];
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
    const audioCtorSpy = vi.fn(() => { throw new Error('HTMLAudio should not run'); });
    vi.stubGlobal('AudioContext', vi.fn(function FakeAudioContextCtor() { return ctx; }));
    vi.stubGlobal('fetch', fetchMock);
    vi.stubGlobal('Audio', audioCtorSpy);

    const { socket } = await connect();
    await waitFor(() => expect(ctx.decodeAudioData).toHaveBeenCalledTimes(6));

    sendState(socket, 12);
    sendSound(socket, 'stone1', 12);
    expect(sources).toHaveLength(0);
    runNextRaf();
    expect(sources).toHaveLength(0);
    runNextRaf();
    expect(sources).toHaveLength(1);
    expect(sources[0].start).toHaveBeenCalledWith(0);
    expect(audioCtorSpy).not.toHaveBeenCalled();
  });

  it('plays sound on the very next animation frame when paintSoundFrames is 1 after canvas paint', async () => {
    const hook = renderHook(() => useGameSession({ token: 'token', deferMoveSoundUntilPaint: true, paintSoundFrames: 1 }));
    act(() => hook.result.current.setSessionId('session-1'));
    await waitFor(() => expect(sockets).toHaveLength(1));
    const socket = sockets[0];

    sendSound(socket, 'stone1', 12);
    sendState(socket, 12);
    expect(requestAnimationFrameMock).not.toHaveBeenCalled();

    act(() => hook.result.current.acknowledgePaintedNode(12));
    expect(requestAnimationFrameMock).toHaveBeenCalledTimes(1);
    expect(played).toEqual([]);

    runNextRaf();
    expect(played).toEqual(['stone1.wav']);
    expect(playedVolumes).toEqual([0.5]);
  });

  it('plays deferred move audio when child Board acknowledges paint inside useLayoutEffect before parent useGameSession', async () => {
    const mockCtx = {
      save: vi.fn(), restore: vi.fn(), beginPath: vi.fn(), arc: vi.fn(), stroke: vi.fn(),
      fill: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), drawImage: vi.fn(), clearRect: vi.fn(),
      fillText: vi.fn(), createRadialGradient: vi.fn(() => ({ addColorStop: vi.fn() })),
      measureText: vi.fn(() => ({ width: 0 })),
      fillStyle: '', strokeStyle: '', font: '', textAlign: '', textBaseline: '',
      lineWidth: 0, lineCap: '', globalAlpha: 1, shadowColor: '', shadowBlur: 0,
      fillRect: vi.fn(),
    };
    const origGetContext = HTMLCanvasElement.prototype.getContext;
    HTMLCanvasElement.prototype.getContext = vi.fn(() => mockCtx) as never;

    const pendingImgs: Array<{ onload: (() => void) | null; src: string }> = [];
    class ReadyImage {
      onload: (() => void) | null = null;
      onerror: (() => void) | null = null;
      constructor() { pendingImgs.push(this); }
      set src(_v: string) { queueMicrotask(() => this.onload?.()); }
    }
    vi.stubGlobal('Image', ReadyImage);

    function Harness() {
      const session = useGameSession({ token: 'token', deferMoveSoundUntilPaint: true, paintSoundFrames: 1 });
      React.useEffect(() => {
        session.setSessionId('session-1');
      }, []);
      return session.gameState ? (
        <Board
          gameState={{
            stones: [],
            history: [],
            analysis: null,
            player_to_move: 'B',
            board_size: [19, 19],
            awaiting_count: false,
            ...session.gameState,
          } as GameState}
          onMove={() => {}}
          analysisToggles={{}}
          onPaintedNode={session.acknowledgePaintedNode}
        />
      ) : null;
    }

    try {
      render(<Harness />);
      await waitFor(() => expect(sockets).toHaveLength(1));
      await act(async () => { await Promise.resolve(); });
      const socket = sockets[0];

      // Advance node: Board child useLayoutEffect fires onPaintedNode(12) BEFORE parent useGameSession useLayoutEffect runs.
      sendState(socket, 12, 'game-1');
      sendSound(socket, 'stone1', 12);
      expect(requestAnimationFrameMock).toHaveBeenCalledTimes(1);
      runNextRaf();
      expect(played).toEqual(['stone1.wav']);

      // Switching game_id in the same commit with a new node must also keep the new paint and drop stale audio.
      sendState(socket, 0, 'game-2');
      sendSound(socket, 'capturing', 0);
      expect(requestAnimationFrameMock).toHaveBeenCalledTimes(2);
      runNextRaf();
      expect(played).toEqual(['stone1.wav', 'capturing.wav']);
    } finally {
      HTMLCanvasElement.prototype.getContext = origGetContext;
    }
  });
});
