/**
 * useSound - Hook for playing sound effects
 *
 * Provides a simple API to play sounds with preloading for instant playback.
 * Sound effects are served from /assets/sounds/
 */

import { useCallback, useEffect, useRef } from 'react';

import {
  STONE_SOUND_TONE_KEY,
  readAudioPref,
  readStoneSoundPref,
  resolveStoneSoundUrl,
} from '../utils/audioPrefs';
import {
  CAPTURE_SOUND_URL,
  STONE_SOUND_URLS,
  getAudioContextState,
  getOrCreateHtmlAudio,
  hasDecodedSoundBuffer,
  hasWebAudio,
  playSoundUrl,
  preloadSoundUrls,
  unlockAudioEngine,
  type SoundPlaybackHandle,
} from '../utils/soundEngine';

export type SoundName = 'stone' | 'capture' | 'correct' | 'incorrect' | 'solved' | 'countdownbeep';

const SOUND_FILES: Record<SoundName, string> = {
  stone: STONE_SOUND_URLS[0],
  capture: CAPTURE_SOUND_URL,
  correct: STONE_SOUND_URLS[1],
  incorrect: '/assets/sounds/boing.wav',
  solved: '/assets/sounds/victory1.mp3',
  countdownbeep: '/assets/sounds/countdownbeep.wav',
};

function resolveSoundTargetUrl(name: SoundName): string | null {
  if (name !== 'stone') return SOUND_FILES[name];
  let hasConfiguredTone = false;
  try {
    hasConfiguredTone = localStorage.getItem(STONE_SOUND_TONE_KEY) !== null;
  } catch {
    hasConfiguredTone = false;
  }
  return hasConfiguredTone
    ? resolveStoneSoundUrl(readStoneSoundPref())
    : resolveStoneSoundUrl('stone1');
}

function preloadSounds(): void {
  if (hasWebAudio()) {
    preloadSoundUrls([...Object.values(SOUND_FILES), ...STONE_SOUND_URLS]);
    return;
  }

  Object.values(SOUND_FILES).forEach((src) => {
    getOrCreateHtmlAudio(src);
  });
  let configuredTone: string | null = null;
  try {
    configuredTone = localStorage.getItem(STONE_SOUND_TONE_KEY);
  } catch {
    configuredTone = null;
  }
  if (configuredTone !== null) {
    const resolved = resolveStoneSoundUrl(readStoneSoundPref());
    if (resolved) {
      getOrCreateHtmlAudio(resolved);
    }
  }
}

/**
 * `countdownbeep.wav` is not a beep — it is a **5.000-second track containing five
 * beeps at 0/1/2/3/4 s**, i.e. the whole "last five seconds" cue, meant to be started
 * once when the window opens and stopped if the player moves inside it (that is what
 * the desktop app does: `gui/controlspanel.py:83,242-247`). Cloning it per call would
 * make five overlapping copies impossible to stop, so it plays on the single cached
 * element and is stoppable. Overlap is still wanted for stone/capture.
 */
const SINGLETON_SOUNDS: ReadonlySet<SoundName> = new Set<SoundName>(['countdownbeep']);

export interface UseSoundReturn {
  /** True only after the browser confirms playback. Existing fire-and-forget callers still work. */
  play: (name: SoundName, options?: { offsetSeconds?: number }) => Promise<boolean>;
  /** Only stops a singleton owned by this hook instance. */
  stop: (name: SoundName) => void;
  /** Call synchronously from a user gesture; never blocks starting a game. */
  unlock: () => Promise<boolean>;
}

type Attempt = { owner: symbol; handle: SoundPlaybackHandle | null };
const attempts = new Map<SoundName, Attempt>();

export function useSound(): UseSoundReturn {
  const owner = useRef(Symbol('sound-owner')).current;

  const stop = useCallback((name: SoundName) => {
    const entry = attempts.get(name);
    if (entry?.owner !== owner) return;
    attempts.delete(name);
    entry.handle?.stop();
  }, [owner]);

  useEffect(() => {
    preloadSounds();
    return () => { SINGLETON_SOUNDS.forEach(stop); };
  }, [stop]);

  const play = useCallback(async (name: SoundName, options?: { offsetSeconds?: number }): Promise<boolean> => {
    if (!readAudioPref('sfx')) return false;
    preloadSounds();
    const targetUrl = resolveSoundTargetUrl(name);
    if (!targetUrl) return false;

    const singleton = SINGLETON_SOUNDS.has(name);
    const webAudioReady = hasWebAudio()
      && getAudioContextState() === 'running'
      && hasDecodedSoundBuffer(targetUrl);

    if (singleton) {
      const existing = attempts.get(name);
      if (existing) {
        attempts.delete(name);
        existing.handle?.stop();
      }
    }

    let endedNaturally = false;
    const attempt: Attempt = { owner, handle: null };
    if (singleton) {
      attempts.set(name, attempt);
    }
    const handle = playSoundUrl(targetUrl, 0.5, {
      singleton,
      offsetSeconds: options?.offsetSeconds,
      onEnded: singleton
        ? () => {
            if (attempts.get(name) === attempt) {
              endedNaturally = true;
              attempts.delete(name);
            }
          }
        : undefined,
    });
    if (!handle) {
      if (singleton && attempts.get(name) === attempt) {
        attempts.delete(name);
      }
      return false;
    }
    attempt.handle = handle;

    if (!webAudioReady) {
      const ok = handle.finished ? await handle.finished : true;
      if (!ok) {
        if (singleton && attempts.get(name) === attempt) stop(name);
        return false;
      }
      if (singleton && !endedNaturally && attempts.get(name) !== attempt) return false;
    }
    if (!readAudioPref('sfx')) {
      if (singleton) {
        if (attempts.get(name) === attempt) stop(name);
      } else {
        handle.stop();
      }
      return false;
    }
    return true;
  }, [owner, stop]);

  const unlock = useCallback(async (): Promise<boolean> => {
    if (!readAudioPref('sfx')) return false;
    preloadSounds();
    unlockAudioEngine();
    if (hasWebAudio() && getAudioContextState() === 'running') {
      return true;
    }

    const name = 'countdownbeep';
    // A gesture during real playback must not interrupt it (including another seat).
    if (attempts.has(name)) return false;
    const audio = getOrCreateHtmlAudio(SOUND_FILES[name]);
    if (!audio) return false;

    const attempt: Attempt = {
      owner,
      handle: {
        stop: () => {
          try {
            audio.pause?.();
            audio.currentTime = 0;
            audio.volume = 0.5;
          } catch {
            /* ignore */
          }
        },
      },
    };
    attempts.set(name, attempt);
    audio.volume = 0;
    try {
      await audio.play();
      if (attempts.get(name) !== attempt) return false;
      stop(name);
      return true;
    } catch {
      if (attempts.get(name) === attempt) stop(name);
      return false;
    }
  }, [owner, stop]);

  return { play, stop, unlock };
}

export default useSound;
