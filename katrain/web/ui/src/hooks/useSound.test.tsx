import { cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const deferred = () => {
  let resolve!: () => void;
  let reject!: (e: unknown) => void;
  const promise = new Promise<void>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};
class FakeAudio {
  static instances: FakeAudio[] = [];
  volume = 1;
  currentTime = 0;
  preload = '';
  constructor(public src = '') { FakeAudio.instances.push(this); }
  play = vi.fn(() => Promise.resolve());
  pause = vi.fn();
  cloneNode() { return new FakeAudio(this.src); }
}
let useSound: typeof import('./useSound').useSound;
const countdown = () => FakeAudio.instances.find(a => a.src.endsWith('countdownbeep.wav'))!;
beforeEach(async () => {
  vi.resetModules();
  localStorage.clear();
  FakeAudio.instances = [];
  vi.stubGlobal('Audio', FakeAudio);
  ({ useSound } = await import('./useSound'));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

describe('useSound actual media attempts', () => {
  it('reports rejection as false and only resolved playback as true', async () => {
    const { result } = renderHook(useSound);
    countdown().play.mockRejectedValueOnce(new DOMException('blocked', 'NotAllowedError'));
    expect(await result.current.play('countdownbeep')).toBe(false);
    const pending = deferred();
    countdown().play.mockReturnValueOnce(pending.promise);
    let finished = false;
    const attempt = result.current.play('countdownbeep').then(ok => { finished = true; return ok; });
    await Promise.resolve();
    expect(finished).toBe(false);
    pending.resolve();
    expect(await attempt).toBe(true);
  });
  it('uses one cached countdown with an offset; stone and capture still overlap', async () => {
    const { result } = renderHook(useSound);
    await result.current.play('countdownbeep', { offsetSeconds: 2 });
    expect(countdown().currentTime).toBe(2);
    await result.current.play('countdownbeep');
    expect(FakeAudio.instances.filter(a => a.src.endsWith('countdownbeep.wav'))).toHaveLength(1);
    await result.current.play('stone');
    await result.current.play('stone');
    await result.current.play('capture');
    expect(FakeAudio.instances.filter(a => a.src.endsWith('stone1.wav'))).toHaveLength(3);
    expect(FakeAudio.instances.filter(a => a.src.endsWith('capturing.wav'))).toHaveLength(2);
    expect(FakeAudio.instances.every(a => a.volume === 0.5)).toBe(true);
  });
  it('does not play or prime when the existing global preference is muted', async () => {
    const { result } = renderHook(useSound);
    localStorage.setItem('kiosk_audio_sfx', 'false');
    expect(await result.current.play('countdownbeep')).toBe(false);
    expect(await result.current.unlock()).toBe(false);
    expect(countdown().play).not.toHaveBeenCalled();
  });
  it('stop invalidates a pending attempt and a late resolve cannot resurrect it', async () => {
    const { result } = renderHook(useSound);
    const pending = deferred();
    countdown().play.mockReturnValueOnce(pending.promise);
    const attempt = result.current.play('countdownbeep');
    result.current.stop('countdownbeep');
    expect(countdown().pause).toHaveBeenCalled();
    expect(countdown().currentTime).toBe(0);
    pending.resolve();
    expect(await attempt).toBe(false);
  });
  it('an old owner stop or late completion cannot stop the new owner', async () => {
    const old = renderHook(useSound);
    const next = renderHook(useSound);
    const pending = deferred();
    countdown().play.mockReturnValueOnce(pending.promise);
    const attempt = old.result.current.play('countdownbeep');
    expect(await next.result.current.play('countdownbeep', { offsetSeconds: 2 })).toBe(true);
    const pauses = countdown().pause.mock.calls.length;
    old.result.current.stop('countdownbeep');
    old.unmount();
    pending.resolve();
    expect(await attempt).toBe(false);
    expect(countdown().pause).toHaveBeenCalledTimes(pauses);
    expect(countdown().currentTime).toBe(2);
  });
  it('primes the same element silently and restores the normal volume', async () => {
    const { result } = renderHook(useSound);
    const pending = deferred();
    countdown().play.mockReturnValueOnce(pending.promise);
    const prime = result.current.unlock();
    expect(countdown().volume).toBe(0);
    pending.resolve();
    expect(await prime).toBe(true);
    expect(countdown().currentTime).toBe(0);
    expect(countdown().volume).toBe(0.5);
    expect(countdown().pause).toHaveBeenCalled();
  });
  it('a late prime cannot pause or mute a real countdown', async () => {
    const { result } = renderHook(useSound);
    const pending = deferred();
    countdown().play.mockReturnValueOnce(pending.promise);
    const prime = result.current.unlock();
    await result.current.play('countdownbeep', { offsetSeconds: 2 });
    const pauses = countdown().pause.mock.calls.length;
    pending.resolve();
    expect(await prime).toBe(false);
    expect(countdown().pause).toHaveBeenCalledTimes(pauses);
    expect(countdown().volume).toBe(0.5);
    expect(countdown().currentTime).toBe(2);
  });
  it('unmount stops an owned pending singleton', async () => {
    const { result, unmount } = renderHook(useSound);
    const pending = deferred();
    countdown().play.mockReturnValueOnce(pending.promise);
    const attempt = result.current.play('countdownbeep');
    unmount();
    pending.resolve();
    expect(await attempt).toBe(false);
  });
  it('uses Web Audio pre-decoded buffers when AudioContext is running and stops active Web Audio singletons on stop/unmount', async () => {
    vi.resetModules();
    FakeAudio.instances = [];
    const sources: Array<{
      buffer: unknown;
      onended: (() => void) | null;
      connect: ReturnType<typeof vi.fn>;
      disconnect: ReturnType<typeof vi.fn>;
      start: ReturnType<typeof vi.fn>;
      stop: ReturnType<typeof vi.fn>;
    }> = [];
    const gains: Array<{ gain: { value: number }; connect: ReturnType<typeof vi.fn>; disconnect: ReturnType<typeof vi.fn> }> = [];
    const ctx = {
      state: 'running' as AudioContextState,
      destination: {},
      resume: vi.fn(async () => {}),
      close: vi.fn(async () => {}),
      decodeAudioData: vi.fn(async () => ({ decoded: true }) as unknown as AudioBuffer),
      createBufferSource: vi.fn(() => {
        const s = { buffer: null, onended: null, connect: vi.fn(), disconnect: vi.fn(), start: vi.fn(), stop: vi.fn() };
        sources.push(s);
        return s as unknown as AudioBufferSourceNode;
      }),
      createGain: vi.fn(() => {
        const g = { gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() };
        gains.push(g);
        return g as unknown as GainNode;
      }),
    };
    const fetchMock = vi.fn(async () => ({ ok: true, arrayBuffer: async () => new ArrayBuffer(4) }));
    vi.stubGlobal('AudioContext', vi.fn(function FakeAudioContextCtor() { return ctx; }));
    vi.stubGlobal('fetch', fetchMock);
    const { resetSoundEngineForTests } = await import('../utils/soundEngine');
    resetSoundEngineForTests();
    const mod = await import('./useSound');
    const { result, unmount } = renderHook(mod.useSound);

    // Wait for eager Web Audio preload across unique SOUND_FILES + stone1..5.wav (9 URLs)
    await vi.waitFor(() => expect(ctx.decodeAudioData).toHaveBeenCalledTimes(9));
    expect(FakeAudio.instances).toHaveLength(0);

    expect(await result.current.play('stone')).toBe(true);
    expect(FakeAudio.instances).toHaveLength(0);
    expect(sources).toHaveLength(1);
    expect(gains[0].gain.value).toBe(0.5);
    expect(sources[0].start).toHaveBeenCalledWith(0);

    // Unlock skips silent HTML5 prime when AudioContext is already running
    expect(await result.current.unlock()).toBe(true);
    expect(FakeAudio.instances).toHaveLength(0);

    // Singleton countdownbeep stops via handle on stop() and on unmount
    expect(await result.current.play('countdownbeep', { offsetSeconds: 2 })).toBe(true);
    expect(sources[1].start).toHaveBeenCalledWith(0, 2);
    result.current.stop('countdownbeep');
    expect(sources[1].stop).toHaveBeenCalledTimes(1);

    expect(await result.current.play('countdownbeep')).toBe(true);
    unmount();
    expect(sources[2].stop).toHaveBeenCalledTimes(1);
  });

  it('stops active HTML5 prime/fallback when Web Audio starts and clears attempts on natural onEnded', async () => {
    vi.resetModules();
    FakeAudio.instances = [];
    const listeners = new Map<string, Set<() => void>>();
    let nextPlayPromise: Promise<void> | null = null;
    class EventedFakeAudio extends FakeAudio {
      constructor(src = '') {
        super(src);
        this.play = vi.fn(() => {
          const p = nextPlayPromise ?? Promise.resolve();
          nextPlayPromise = null;
          return p;
        });
      }
      addEventListener = vi.fn((type: string, fn: () => void) => {
        const set = listeners.get(type) ?? new Set();
        set.add(fn);
        listeners.set(type, set);
      });
      removeEventListener = vi.fn((type: string, fn: () => void) => {
        listeners.get(type)?.delete(fn);
      });
    }
    vi.stubGlobal('Audio', EventedFakeAudio);

    const sources: Array<{
      buffer: unknown;
      onended: (() => void) | null;
      connect: ReturnType<typeof vi.fn>;
      disconnect: ReturnType<typeof vi.fn>;
      start: ReturnType<typeof vi.fn>;
      stop: ReturnType<typeof vi.fn>;
    }> = [];
    const ctx = {
      state: 'suspended' as AudioContextState,
      destination: {},
      resume: vi.fn(async () => {}),
      close: vi.fn(async () => {}),
      decodeAudioData: vi.fn(async () => ({ decoded: true }) as unknown as AudioBuffer),
      createBufferSource: vi.fn(() => {
        const s = { buffer: null, onended: null, connect: vi.fn(), disconnect: vi.fn(), start: vi.fn(), stop: vi.fn() };
        sources.push(s);
        return s as unknown as AudioBufferSourceNode;
      }),
      createGain: vi.fn(() => ({ gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }) as unknown as GainNode),
    };
    const fetchMock = vi.fn(async () => ({ ok: true, arrayBuffer: async () => new ArrayBuffer(4) }));
    vi.stubGlobal('AudioContext', vi.fn(function FakeTransitionAudioContext() { return ctx; }));
    vi.stubGlobal('fetch', fetchMock);

    const { resetSoundEngineForTests } = await import('../utils/soundEngine');
    resetSoundEngineForTests();
    const mod = await import('./useSound');
    const { result } = renderHook(mod.useSound);

    await vi.waitFor(() => expect(ctx.decodeAudioData).toHaveBeenCalledTimes(9));

    // 1. HTML5 silent prime started while ctx is suspended must stop cleanly when Web Audio starts
    const pendingPrime = deferred();
    nextPlayPromise = pendingPrime.promise;
    const primePromise = result.current.unlock();
    expect(countdown().volume).toBe(0);

    ctx.state = 'running';
    expect(await result.current.play('countdownbeep')).toBe(true);
    expect(countdown().pause).toHaveBeenCalled();
    expect(countdown().volume).toBe(0.5);
    expect(countdown().currentTime).toBe(0);
    expect(sources).toHaveLength(1);
    expect(sources[0].start).toHaveBeenCalledWith(0);

    // Late prime resolution cannot stop or clobber Web Audio countdown
    pendingPrime.resolve();
    expect(await primePromise).toBe(false);
    expect(sources[0].stop).not.toHaveBeenCalled();

    // 2. Explicit Web Audio restart without offsetSeconds stops prior source and starts new one
    expect(await result.current.play('countdownbeep')).toBe(true);
    expect(sources[0].stop).toHaveBeenCalledTimes(1);
    expect(sources).toHaveLength(2);
    expect(sources[1].start).toHaveBeenCalledWith(0);

    // 3. Natural Web Audio onended clears attempts so subsequent suspended unlock() works
    sources[1].onended?.();
    ctx.state = 'suspended';
    expect(await result.current.unlock()).toBe(true);

    // 4. Active HTML5 fallback stops when Web Audio becomes ready
    expect(await result.current.play('countdownbeep')).toBe(true);
    const pausesBeforeWebAudio = countdown().pause.mock.calls.length;
    ctx.state = 'running';
    expect(await result.current.play('countdownbeep')).toBe(true);
    expect(countdown().pause).toHaveBeenCalledTimes(pausesBeforeWebAudio + 1);
    expect(sources).toHaveLength(3);

    // 5. HTML5 ended clears attempts too
    result.current.stop('countdownbeep');
    ctx.state = 'suspended';
    expect(await result.current.play('countdownbeep')).toBe(true);
    for (const fn of [...(listeners.get('ended') ?? [])]) fn();
    expect(await result.current.unlock()).toBe(true);

    resetSoundEngineForTests();
  });
});
