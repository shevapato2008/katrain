export interface SoundPlaybackHandle {
  stop: () => void;
  finished?: Promise<boolean>;
}

export interface PlaySoundOptions {
  singleton?: boolean;
  offsetSeconds?: number;
}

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

function ensureAudioContext(): AudioContext | null {
  const Ctor = getAudioContextCtor();
  if (!Ctor) {
    audioCtx = null;
    audioCtxCtor = null;
    return null;
  }
  if (audioCtx && audioCtxCtor === Ctor) {
    return audioCtx;
  }
  if (audioCtx && audioCtxCtor !== Ctor) {
    audioCtx = null;
    audioCtxCtor = null;
    audioCtxFailed = false;
    bufferCache.clear();
    inflightDecodes.clear();
    activeSingletons.clear();
  }
  if (audioCtxFailed) return null;
  try {
    audioCtx = new Ctor();
    audioCtxCtor = Ctor;
    return audioCtx;
  } catch {
    audioCtxFailed = true;
    return null;
  }
}

function tryResumeContext(ctx: AudioContext): void {
  try {
    const maybePromise = ctx.resume?.();
    if (maybePromise && typeof maybePromise.catch === 'function') {
      maybePromise.catch(() => {});
    }
  } catch {
    /* ignore resume errors */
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

  const source = ctx.createBufferSource();
  source.buffer = buffer;
  const gain = ctx.createGain();
  gain.gain.value = volume;
  source.connect(gain);
  gain.connect(ctx.destination);

  let stopped = false;
  const disconnectNodes = () => {
    try {
      source.disconnect();
    } catch {
      /* ignore */
    }
    try {
      gain.disconnect();
    } catch {
      /* ignore */
    }
  };

  const handle: SoundPlaybackHandle = {
    stop: () => {
      if (stopped) return;
      stopped = true;
      if (singleton && activeSingletons.get(url) === handle) {
        activeSingletons.delete(url);
      }
      try {
        source.stop();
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
  };

  const offset = Math.max(0, options?.offsetSeconds ?? 0);
  if (offset > 0) {
    source.start(0, offset);
  } else {
    source.start(0);
  }
  return handle;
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

  try {
    target.volume = volume;
    target.currentTime = Math.max(0, options?.offsetSeconds ?? 0);
    const playResult = target.play() as Promise<unknown> | undefined;
    const finished = playResult && typeof playResult.then === 'function'
      ? playResult.then(() => true, () => false)
      : Promise.resolve(true);
    return {
      stop: () => {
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
  htmlCache.clear();
}
