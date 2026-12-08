import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  getOrCreateHtmlAudio,
  hasWebAudio,
  playSoundUrl,
  preloadSoundUrl,
  resetSoundEngineForTests,
  unlockAudioEngine,
} from './soundEngine';

interface MockBufferSource {
  buffer: AudioBuffer | null;
  onended: (() => void) | null;
  connect: ReturnType<typeof vi.fn>;
  disconnect: ReturnType<typeof vi.fn>;
  start: ReturnType<typeof vi.fn>;
  stop: ReturnType<typeof vi.fn>;
}

interface MockGainNode {
  gain: { value: number };
  connect: ReturnType<typeof vi.fn>;
  disconnect: ReturnType<typeof vi.fn>;
}

function createFakeAudioContext(initialState: AudioContextState = 'running') {
  const sources: MockBufferSource[] = [];
  const gains: MockGainNode[] = [];
  const destination = { kind: 'destination' } as unknown as AudioDestinationNode;
  const ctx = {
    state: initialState,
    destination,
    resume: vi.fn(async () => {
      ctx.state = 'running';
    }),
    close: vi.fn(async () => {
      ctx.state = 'closed';
    }),
    decodeAudioData: vi.fn(async (buf: ArrayBuffer) => ({ byteLength: buf.byteLength }) as unknown as AudioBuffer),
    createBufferSource: vi.fn(() => {
      const source: MockBufferSource = {
        buffer: null,
        onended: null,
        connect: vi.fn(),
        disconnect: vi.fn(),
        start: vi.fn(),
        stop: vi.fn(),
      };
      sources.push(source);
      return source as unknown as AudioBufferSourceNode;
    }),
    createGain: vi.fn(() => {
      const gain: MockGainNode = {
        gain: { value: 1 },
        connect: vi.fn(),
        disconnect: vi.fn(),
      };
      gains.push(gain);
      return gain as unknown as GainNode;
    }),
  };
  return { ctx, sources, gains, destination };
}

describe('soundEngine', () => {
  beforeEach(() => {
    resetSoundEngineForTests();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    resetSoundEngineForTests();
    vi.unstubAllGlobals();
  });

  it('preloads, decodes, and plays synchronously via Web Audio without constructing HTMLAudio', async () => {
    const { ctx, sources, gains, destination } = createFakeAudioContext('running');
    const FakeAudioContext = vi.fn(function FakeAudioContextCtor() {
      return ctx;
    });
    const arrayBuffer = new ArrayBuffer(16);
    const fetchMock = vi.fn(async () => ({
      ok: true,
      arrayBuffer: async () => arrayBuffer,
    }));
    const AudioSpy = vi.fn(function FailIfCalled() {
      throw new Error('HTMLAudio should not be instantiated when Web Audio buffer is ready');
    });

    vi.stubGlobal('AudioContext', FakeAudioContext);
    vi.stubGlobal('fetch', fetchMock);
    vi.stubGlobal('Audio', AudioSpy);

    expect(hasWebAudio()).toBe(true);

    const [b1, b2] = await Promise.all([
      preloadSoundUrl('/assets/sounds/stone1.wav'),
      preloadSoundUrl('/assets/sounds/stone1.wav'),
    ]);
    expect(b1).toBeTruthy();
    expect(b2).toBe(b1);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(ctx.decodeAudioData).toHaveBeenCalledTimes(1);

    const handle = playSoundUrl('/assets/sounds/stone1.wav', 0.42);
    expect(handle).not.toBeNull();
    expect(AudioSpy).not.toHaveBeenCalled();
    expect(sources).toHaveLength(1);
    expect(sources[0].buffer).toBe(b1);
    expect(gains[0].gain.value).toBe(0.42);
    expect(sources[0].connect).toHaveBeenCalledWith(gains[0]);
    expect(gains[0].connect).toHaveBeenCalledWith(destination);
    expect(sources[0].start).toHaveBeenCalledWith(0);

    handle!.stop();
    expect(sources[0].stop).toHaveBeenCalledTimes(1);
    expect(sources[0].disconnect).toHaveBeenCalledTimes(1);
  });

  it('supports webkitAudioContext and singleton suppression until onended or stop()', async () => {
    const { ctx, sources } = createFakeAudioContext('running');
    vi.stubGlobal('AudioContext', undefined);
    vi.stubGlobal('webkitAudioContext', vi.fn(function FakeWebkitAudioContext() {
      return ctx;
    }));
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: true,
      arrayBuffer: async () => new ArrayBuffer(8),
    })));

    expect(hasWebAudio()).toBe(true);
    await preloadSoundUrl('/assets/sounds/countdownbeep.wav');

    const h1 = playSoundUrl('/assets/sounds/countdownbeep.wav', 0.5, { singleton: true, offsetSeconds: 2 });
    expect(h1).not.toBeNull();
    expect(sources).toHaveLength(1);
    expect(sources[0].start).toHaveBeenCalledWith(0, 2);

    // Overlapping singleton call while active is suppressed.
    const h2 = playSoundUrl('/assets/sounds/countdownbeep.wav', 0.5, { singleton: true });
    expect(h2).toBeNull();
    expect(sources).toHaveLength(1);

    // onended clears singleton lock.
    sources[0].onended?.();
    const h3 = playSoundUrl('/assets/sounds/countdownbeep.wav', 0.5, { singleton: true });
    expect(h3).not.toBeNull();
    expect(sources).toHaveLength(2);

    // stop() also clears singleton lock.
    h3!.stop();
    const h4 = playSoundUrl('/assets/sounds/countdownbeep.wav', 0.5, { singleton: true });
    expect(h4).not.toBeNull();
    expect(sources).toHaveLength(3);
  });

  it('when AudioContext is suspended, calls resume(), falls back to HTML5 audio, and installs passive one-time unlock listeners', () => {
    let allowUnlock = false;
    const { ctx } = createFakeAudioContext('suspended');
    ctx.resume.mockImplementation(async () => {
      if (allowUnlock) ctx.state = 'running';
    });
    const played: string[] = [];
    class FakeAudio {
      volume = 1;
      currentTime = 0;
      preload = '';
      paused = true;
      ended = false;
      constructor(public src: string) {}
      play = vi.fn(() => {
        played.push(this.src);
        return Promise.resolve();
      });
      pause = vi.fn();
      cloneNode() {
        return new FakeAudio(this.src);
      }
    }

    vi.stubGlobal('AudioContext', vi.fn(function FakeSuspendedAudioContext() {
      return ctx;
    }));
    vi.stubGlobal('Audio', FakeAudio);
    const addSpy = vi.spyOn(window, 'addEventListener');
    const removeSpy = vi.spyOn(window, 'removeEventListener');

    unlockAudioEngine();
    expect(ctx.resume).toHaveBeenCalledTimes(1);
    expect(addSpy).toHaveBeenCalledWith('pointerdown', expect.any(Function), { once: true, passive: true });
    expect(addSpy).toHaveBeenCalledWith('keydown', expect.any(Function), { once: true, passive: true });
    expect(addSpy).toHaveBeenCalledWith('touchstart', expect.any(Function), { once: true, passive: true });

    const handle = playSoundUrl('/assets/sounds/stone1.wav', 0.5);
    expect(handle).not.toBeNull();
    expect(ctx.resume).toHaveBeenCalledTimes(2);
    expect(played).toEqual(['/assets/sounds/stone1.wav']);

    // Simulating first user gesture resumes ctx and removes all unlock listeners.
    allowUnlock = true;
    window.dispatchEvent(new Event('pointerdown'));
    expect(ctx.resume).toHaveBeenCalledTimes(3);
    expect(ctx.state).toBe('running');
    expect(removeSpy).toHaveBeenCalledWith('pointerdown', expect.any(Function));
    expect(removeSpy).toHaveBeenCalledWith('keydown', expect.any(Function));
    expect(removeSpy).toHaveBeenCalledWith('touchstart', expect.any(Function));
  });

  it('when AudioContext is undefined, refreshes stale Audio classes, reuses minimal/paused elements, and clones overlapping playable elements', () => {
    vi.stubGlobal('AudioContext', undefined);
    vi.stubGlobal('webkitAudioContext', undefined);
    expect(hasWebAudio()).toBe(false);

    // Suite A: minimal MockAudio lacking cloneNode/paused/ended
    const playedA: string[] = [];
    class MinimalMockAudio {
      currentTime = 0;
      volume = 1;
      constructor(public src: string) {}
      play = vi.fn(() => {
        playedA.push(this.src);
        return Promise.resolve();
      });
    }
    vi.stubGlobal('Audio', MinimalMockAudio);

    const a1 = getOrCreateHtmlAudio('/assets/sounds/stone1.wav');
    expect(a1).toBeInstanceOf(MinimalMockAudio);
    playSoundUrl('/assets/sounds/stone1.wav', 0.5);
    playSoundUrl('/assets/sounds/stone1.wav', 0.5);
    expect(playedA).toEqual(['/assets/sounds/stone1.wav', '/assets/sounds/stone1.wav']);

    // Suite B: new Audio class without resetSoundEngineForTests() refreshes stale cache entry!
    const createdB: FakeAudioB[] = [];
    class FakeAudioB {
      currentTime = 0;
      volume = 1;
      paused = false;
      ended = false;
      constructor(public src: string) {
        createdB.push(this);
      }
      play = vi.fn(() => Promise.resolve());
      pause = vi.fn();
      cloneNode() {
        return new FakeAudioB(this.src);
      }
    }
    vi.stubGlobal('Audio', FakeAudioB);

    const b1 = getOrCreateHtmlAudio('/assets/sounds/stone1.wav');
    expect(b1).toBeInstanceOf(FakeAudioB);
    expect(b1).not.toBe(a1);
    expect(createdB).toHaveLength(1);

    // Playing while !paused && !ended clones once per play.
    playSoundUrl('/assets/sounds/stone1.wav', 0.5);
    expect(createdB).toHaveLength(2);

    // Marking cached entry paused reuses cached entry instead of cloning.
    (b1 as unknown as FakeAudioB).paused = true;
    playSoundUrl('/assets/sounds/stone1.wav', 0.5);
    expect(createdB).toHaveLength(2);

    // Marking ended also reuses cached entry.
    (b1 as unknown as FakeAudioB).paused = false;
    (b1 as unknown as FakeAudioB).ended = true;
    playSoundUrl('/assets/sounds/stone1.wav', 0.5);
    expect(createdB).toHaveLength(2);
  });
});
