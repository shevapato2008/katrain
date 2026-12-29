export interface SoundPlaybackHandle {
  stop: () => void;
  finished?: Promise<boolean>;
}

export interface PlaySoundOptions {
  singleton?: boolean;
  offsetSeconds?: number;
  onEnded?: () => void;
}

export const STONE_SOUND_URLS = [
  '/assets/sounds/stone1.wav',
  '/assets/sounds/stone2.wav',
  '/assets/sounds/stone3.wav',
  '/assets/sounds/stone4.wav',
  '/assets/sounds/stone5.wav',
] as const;

export const CAPTURE_SOUND_URL = '/assets/sounds/capturing.wav';

export const SESSION_PRELOAD_SOUNDS = [
  ...STONE_SOUND_URLS,
  CAPTURE_SOUND_URL,
] as const;

type AudioContextCtor = typeof AudioContext;

const UNLOCK_EVENTS = ['pointerdown', 'keydown', 'touchstart'] as const;

let audioCtx: AudioContext | null = null;
let audioCtxCtor: unknown = null;
let audioCtxFailed = false;
let unlockListenersInstalled = false;
let gestureCleanup: (() => void) | null = null;

const bufferCache = new Map<string, AudioBuffer>();
const inflightDecodes = new Map<string, Promise<AudioBuffer | null>>();
const htmlCache = new Map<string, HTMLAudioElement>();
const activeSingletons = new Map<string, SoundPlaybackHandle>();
const htmlEndedCleanups = new WeakMap<HTMLAudioElement, () => void>();

function getAudioContextCtor(): AudioContextCtor | null {
  const win = typeof window !== 'undefined'
    ? (window as unknown as { AudioContext?: AudioContextCtor; webkitAudioContext?: AudioContextCtor })
    : null;
  const gbl = typeof globalThis !== 'undefined'
    ? (globalThis as unknown as { AudioContext?: AudioContextCtor; webkitAudioContext?: AudioContextCtor })
    : null;
  const ctor = win?.AudioContext ?? win?.webkitAudioContext ?? gbl?.AudioContext ?? gbl?.webkitAudioContext;
  return typeof ctor === 'function' ? ctor : null;
}

function resetAudioContextState(): void {
  removeGestureUnlockListeners();
  for (const handle of activeSingletons.values()) {
    try {
      handle.stop();
    } catch {
      /* ignore */
    }
  }
  activeSingletons.clear();
  if (audioCtx) {
    try {
      const closed = audioCtx.close?.();
      if (closed && typeof closed.catch === 'function') {
        closed.catch(() => {});
      }
    } catch {
      /* ignore */
    }
  }
  audioCtx = null;
  audioCtxCtor = null;
  audioCtxFailed = false;
  bufferCache.clear();
  inflightDecodes.clear();
}

function ensureAudioContext(): AudioContext | null {
  const Ctor = getAudioContextCtor();
  if (!Ctor) {
    if (audioCtx || audioCtxCtor || audioCtxFailed) {
      resetAudioContextState();
    }
    return null;
  }
  if (audioCtx && audioCtxCtor === Ctor) {
    return audioCtx;
  }
  if (audioCtxCtor !== Ctor) {
    resetAudioContextState();
  }
  if (audioCtxFailed) return null;
  audioCtxCtor = Ctor;
  try {
    audioCtx = new Ctor();
    return audioCtx;
  } catch {
    audioCtxFailed = true;
    return null;
  }
}

function tryResumeContext(ctx: AudioContext): void {
  const rearmIfStillSuspended = () => {
    if (audioCtx === ctx && ctx.state === 'suspended') {
      installGestureUnlockListeners();
    }
  };
  try {
    const maybePromise = ctx.resume?.();
    if (maybePromise && typeof maybePromise.then === 'function') {
      maybePromise.then(rearmIfStillSuspended, rearmIfStillSuspended);
    } else {
      rearmIfStillSuspended();
    }
  } catch {
    rearmIfStillSuspended();
  }
}

function removeGestureUnlockListeners(): void {
  if (gestureCleanup) {
    gestureCleanup();
    gestureCleanup = null;
  }
  unlockListenersInstalled = false;
}

function installGestureUnlockListeners(): void {
  if (unlockListenersInstalled || typeof window === 'undefined') return;
  unlockListenersInstalled = true;
  const onGesture = () => {
    removeGestureUnlockListeners();
    const ctx = ensureAudioContext();
    if (ctx && ctx.state === 'suspended') {
      tryResumeContext(ctx);
    }
  };
  for (const eventName of UNLOCK_EVENTS) {
    window.addEventListener(eventName, onGesture, { once: true, passive: true });
  }
  gestureCleanup = () => {
    for (const eventName of UNLOCK_EVENTS) {
      window.removeEventListener(eventName, onGesture);
    }
  };
}

export function hasWebAudio(): boolean {
  return getAudioContextCtor() !== null;
}

export function getAudioContextState(): AudioContextState | null {
  const ctx = ensureAudioContext();
  return ctx ? ctx.state : null;
}

export function hasDecodedSoundBuffer(url: string): boolean {
  return bufferCache.has(url);
}

export function unlockAudioEngine(): void {
  if (!hasWebAudio()) return;
  const ctx = ensureAudioContext();
  if (!ctx) return;
  if (ctx.state === 'suspended') {
    tryResumeContext(ctx);
    installGestureUnlockListeners();
  }
}

export function preloadSoundUrls(urls: Iterable<string>): void {
  if (!hasWebAudio()) return;
  unlockAudioEngine();
  for (const url of new Set(urls)) {
    void preloadSoundUrl(url);
  }
}

export function preloadSessionSounds(): void {
  preloadSoundUrls(SESSION_PRELOAD_SOUNDS);
}

export async function preloadSoundUrl(url: string): Promise<AudioBuffer | null> {
  if (!url) return null;
  const ctx = ensureAudioContext();
  if (!ctx || typeof fetch !== 'function') return null;

  const cached = bufferCache.get(url);
  if (cached) return cached;

  const inflight = inflightDecodes.get(url);
  if (inflight) return inflight;

  let task: Promise<AudioBuffer | null> | null = null;
  task = (async (): Promise<AudioBuffer | null> => {
    try {
      const response = await fetch(url);
      if (!response || (typeof response.ok === 'boolean' && !response.ok)) {
        return null;
      }
      const arrayBuffer = await response.arrayBuffer();
      const activeCtx = ensureAudioContext();
      if (!activeCtx || activeCtx !== ctx) return null;
      const decoded = await activeCtx.decodeAudioData(arrayBuffer);
      if (decoded && ensureAudioContext() === ctx) {
        bufferCache.set(url, decoded);
        return decoded;
      }
      return null;
    } catch {
      return null;
    } finally {
      if (task && inflightDecodes.get(url) === task) {
        inflightDecodes.delete(url);
      }
    }
  })();

  inflightDecodes.set(url, task);
  return task;
}

export function getOrCreateHtmlAudio(url: string): HTMLAudioElement | null {
  if (!url || typeof Audio !== 'function') return null;
  const cached = htmlCache.get(url);
  const stale = cached !== undefined && !(cached instanceof Audio);
  if (cached && !stale) {
    return cached;
  }
  try {
    const audio = new Audio(url);
    audio.preload = 'auto';
    audio.volume = 0.5;
    htmlCache.set(url, audio);
    return audio;
  } catch {
    return null;
  }
}

function playWebAudioBuffer(
  ctx: AudioContext,
  url: string,
  buffer: AudioBuffer,
  volume: number,
  options?: PlaySoundOptions,
): SoundPlaybackHandle | null {
  const singleton = Boolean(options?.singleton);
  if (singleton && activeSingletons.has(url)) {
    return null;
  }

  let source: AudioBufferSourceNode | null = null;
  let gain: GainNode | null = null;
  let stopped = false;

  const disconnectNodes = () => {
    try {
      source?.disconnect();
    } catch {
      /* ignore */
    }
    try {
      gain?.disconnect();
    } catch {
      /* ignore */
    }
  };

  let handle: SoundPlaybackHandle | null = null;
  try {
    source = ctx.createBufferSource();
    source.buffer = buffer;
    gain = ctx.createGain();
    gain.gain.value = volume;
    source.connect(gain);
    gain.connect(ctx.destination);

    handle = {
      stop: () => {
        if (stopped) return;
        stopped = true;
        if (singleton && activeSingletons.get(url) === handle) {
          activeSingletons.delete(url);
        }
        try {
          source?.stop();
        } catch {
          /* ignore if already ended */
        }
        disconnectNodes();
      },
      finished: Promise.resolve(true),
    };

    if (singleton) {
      activeSingletons.set(url, handle);
    }
    source.onended = () => {
      if (singleton && activeSingletons.get(url) === handle) {
        activeSingletons.delete(url);
      }
      disconnectNodes();
      if (!stopped) {
        options?.onEnded?.();
      }
    };

    const offset = Math.max(0, options?.offsetSeconds ?? 0);
    if (offset > 0) {
      source.start(0, offset);
    } else {
      source.start(0);
    }
    return handle;
  } catch {
    stopped = true;
    if (singleton && handle && activeSingletons.get(url) === handle) {
      activeSingletons.delete(url);
    }
    if (source) {
      source.onended = null;
    }
    disconnectNodes();
    return null;
  }
}

function playHtmlAudioFallback(
  url: string,
  volume: number,
  options?: PlaySoundOptions,
): SoundPlaybackHandle | null {
  const cached = getOrCreateHtmlAudio(url);
  if (!cached) return null;

  let target: HTMLAudioElement;
  if (options?.singleton) {
    target = cached;
    try {
      target.pause?.();
    } catch {
      /* ignore */
    }
  } else {
    const canReuseCached = Boolean(cached.paused || cached.ended || typeof cached.cloneNode !== 'function');
    if (canReuseCached) {
      target = cached;
    } else {
      try {
        target = cached.cloneNode() as HTMLAudioElement;
      } catch {
        target = cached;
      }
    }
  }

  htmlEndedCleanups.get(target)?.();
  let cleanupEnded: (() => void) | null = null;
  const onEnded = options?.onEnded;
  if (onEnded) {
    if (typeof target.addEventListener === 'function') {
      const handleEnded = () => {
        cleanupEnded?.();
        onEnded();
      };
      target.addEventListener('ended', handleEnded, { once: true });
      cleanupEnded = () => {
        cleanupEnded = null;
        htmlEndedCleanups.delete(target);
        target.removeEventListener?.('ended', handleEnded);
      };
    } else {
      const prevOnEnded = target.onended;
      const handleEnded = function (this: GlobalEventHandlers, ev: Event) {
        cleanupEnded?.();
        onEnded();
        if (typeof prevOnEnded === 'function') {
          return prevOnEnded.call(this, ev);
        }
      };
      target.onended = handleEnded;
      cleanupEnded = () => {
        cleanupEnded = null;
        htmlEndedCleanups.delete(target);
        if (target.onended === handleEnded) {
          target.onended = prevOnEnded ?? null;
        }
      };
    }
    htmlEndedCleanups.set(target, cleanupEnded);
  }

  try {
    target.volume = volume;
    target.currentTime = Math.max(0, options?.offsetSeconds ?? 0);
    const playResult = target.play() as Promise<unknown> | undefined;
    const finished = playResult && typeof playResult.then === 'function'
      ? playResult.then(
          () => true,
          () => {
            cleanupEnded?.();
            return false;
          },
        )
      : Promise.resolve(true);
    return {
      stop: () => {
        cleanupEnded?.();
        try {
          target.pause?.();
          target.currentTime = 0;
          target.volume = volume;
        } catch {
          /* ignore */
        }
      },
      finished,
    };
  } catch {
    cleanupEnded?.();
    return null;
  }
}

export function playSoundUrl(
  url: string,
  volume = 0.5,
  options?: PlaySoundOptions,
): SoundPlaybackHandle | null {
  if (!url) return null;

  const ctx = ensureAudioContext();
  if (ctx) {
    if (ctx.state === 'suspended') {
      tryResumeContext(ctx);
      if (!bufferCache.has(url)) {
        void preloadSoundUrl(url);
      }
    } else if (ctx.state === 'running') {
      const buffer = bufferCache.get(url);
      if (buffer) {
        return playWebAudioBuffer(ctx, url, buffer, volume, options);
      }
      void preloadSoundUrl(url);
    }
  }

  return playHtmlAudioFallback(url, volume, options);
}

export function resetSoundEngineForTests(): void {
  resetAudioContextState();
  htmlCache.clear();
}
