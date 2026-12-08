import { describe, it, expect, beforeEach, vi, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';

import { readAudioPref, writeAudioPref, subscribeAudioPref, previewStoneSound } from './audioPrefs';
import { preloadSoundUrl, resetSoundEngineForTests } from './soundEngine';
import { useSound } from '../hooks/useSound';
import { useVoice } from '../kiosk/hooks/useVoice';

/**
 * 声音开关。挡的是三件事,每一件都真发生过或差一点发生:
 *
 * ① **关不掉的静音**。原来 `useSound` 导出的 `setEnabled` 写在 `useRef` 里 ——
 *    每个 hook 实例各一份,而音频缓存是模块级的。A 组件静音,B 组件照响。
 *    它零调用点,所以从来没人发现;接到设置开关上的那天才会炸。
 * ② **两把混成一把**。落子音效和实体盘引导语不是一件事。
 * ③ **读不出来就静音**。默认必须是**开** —— 隐私模式下 localStorage 抛异常,
 *    「抛了就当关」会让一台好盒子悄悄变哑,而且屏上写着「开」。
 */

const played: string[] = [];
const audioInstances: FakeAudio[] = [];

class FakeAudio {
  src: string;
  volume = 1;
  preload = '';
  constructor(src = '') {
    this.src = src;
    audioInstances.push(this);
  }
  play = vi.fn(() => { played.push(this.src); return Promise.resolve(); });
  pause = vi.fn();
  cloneNode() { return new FakeAudio(this.src); }
}

beforeEach(() => {
  resetSoundEngineForTests();
  played.length = 0;
  audioInstances.length = 0;
  localStorage.clear();
  vi.stubGlobal('Audio', FakeAudio);
});
afterEach(() => {
  resetSoundEngineForTests();
  vi.unstubAllGlobals();
});

describe('audioPrefs —— 出厂是开的,读不出来也是开的', () => {
  it('没存过 ⇒ 两把都开', () => {
    expect(readAudioPref('sfx')).toBe(true);
    expect(readAudioPref('voice')).toBe(true);
  });

  it('存过就照存的来,而且两把互不影响', () => {
    writeAudioPref('sfx', false);
    expect(readAudioPref('sfx')).toBe(false);
    expect(readAudioPref('voice')).toBe(true);
  });

  it('值认不出来 ⇒ 当开', () => {
    localStorage.setItem('kiosk_audio_sfx', 'yes-please');
    expect(readAudioPref('sfx')).toBe(true);
  });

  it('localStorage 整个抛异常(隐私模式)⇒ 当开,不是当关', () => {
    const spy = vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new DOMException('denied');
    });
    expect(readAudioPref('sfx')).toBe(true);
    spy.mockRestore();
  });

  it('存不下也要让本次会话生效 —— 照样通知订阅者', () => {
    const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('quota');
    });
    const seen = vi.fn();
    const off = subscribeAudioPref(seen);
    writeAudioPref('sfx', false);
    expect(seen).toHaveBeenCalled();
    off();
    spy.mockRestore();
  });

  it('退订之后不再收到通知', () => {
    const seen = vi.fn();
    subscribeAudioPref(seen)();
    writeAudioPref('voice', false);
    expect(seen).not.toHaveBeenCalled();
  });
});

describe('播放那一侧真的读它 —— 判据不落在键名上', () => {
  it('音效关掉之后 play 一声不响', () => {
    const { result } = renderHook(() => useSound());
    act(() => { void result.current.play('stone'); });
    expect(played).toHaveLength(1);

    act(() => writeAudioPref('sfx', false));
    act(() => { void result.current.play('stone'); });
    expect(played).toHaveLength(1);   // 没多出来
  });

  // ① 那条 bug 的判据:**在别处静音,这里也要哑**。
  // 老实现里 `enabledRef` 每个实例一份 ⇒ 这一条必红。
  it('一处关掉,另一处也哑 —— 静音是全局的,不是每个组件各一份', () => {
    const a = renderHook(() => useSound());
    const b = renderHook(() => useSound());
    act(() => writeAudioPref('sfx', false));
    act(() => { void a.result.current.play('stone'); });
    act(() => { void b.result.current.play('capture'); });
    expect(played).toEqual([]);
  });

  it('开关是**现读**的 —— 设置屏可以在任意一屏开着的时候改', () => {
    const { result } = renderHook(() => useSound());
    act(() => writeAudioPref('sfx', false));
    act(() => { void result.current.play('stone'); });
    act(() => writeAudioPref('sfx', true));
    act(() => { void result.current.play('stone'); });
    expect(played).toHaveLength(1);
  });

  it('语音关掉之后 speak 一声不响,而且不影响音效', () => {
    const voice = renderHook(() => useVoice());
    const sound = renderHook(() => useSound());
    act(() => writeAudioPref('voice', false));

    act(() => voice.result.current.speak('place_black'));
    expect(played).toEqual([]);

    act(() => { void sound.result.current.play('stone'); });
    expect(played).toHaveLength(1);   // 另一把没被连累
  });

  it('第二句先暂停第一句,再开始播放', () => {
    const { result } = renderHook(() => useVoice());

    act(() => result.current.speak('clear_board'));
    const first = audioInstances[0];
    expect(first.volume).toBe(0.5);
    act(() => result.current.speak('place_black'));
    const second = audioInstances[1];
    expect(second.volume).toBe(0.5);

    expect(first.pause).toHaveBeenCalledOnce();
    expect(first.pause.mock.invocationCallOrder[0]).toBeLessThan(second.play.mock.invocationCallOrder[0]);
    expect(played).toEqual([
      '/assets/sounds/voice/clear_board.mp3',
      '/assets/sounds/voice/place_black.mp3',
    ]);
  });

  it('播放中关掉语音后再次 speak,会暂停旧语音但不创建或播放新语音', () => {
    const { result } = renderHook(() => useVoice());

    act(() => result.current.speak('clear_board'));
    const first = audioInstances[0];
    act(() => writeAudioPref('voice', false));
    act(() => result.current.speak('place_black'));

    expect(first.pause).toHaveBeenCalledOnce();
    expect(audioInstances).toHaveLength(1);
    expect(played).toEqual(['/assets/sounds/voice/clear_board.mp3']);
  });

  it('显式 stop 暂停并释放当前语音,之后 speak 不会再暂停旧语音', () => {
    const { result } = renderHook(() => useVoice());

    act(() => result.current.speak('clear_board'));
    const first = audioInstances[0];
    act(() => result.current.stop());
    expect(first.pause).toHaveBeenCalledOnce();

    act(() => result.current.speak('stone_offcenter'));
    expect(first.pause).toHaveBeenCalledOnce();
    expect(played).toEqual([
      '/assets/sounds/voice/clear_board.mp3',
      '/assets/sounds/voice/stone_offcenter.mp3',
    ]);
  });

  it('卸载时暂停当前持有的第二句语音', () => {
    const { result, unmount } = renderHook(() => useVoice());

    act(() => result.current.speak('clear_board'));
    act(() => result.current.speak('suspected_move'));
    const second = audioInstances[1];
    unmount();

    expect(second.pause).toHaveBeenCalledOnce();
  });

  it('previewStoneSound plays selected stone tone via soundEngine and preloads Web Audio buffers', async () => {
    previewStoneSound('off');
    expect(played).toEqual([]);

    previewStoneSound('stone3');
    expect(played).toEqual(['/assets/sounds/stone3.wav']);
    expect(audioInstances.at(-1)?.volume).toBe(0.5);

    resetSoundEngineForTests();
    audioInstances.length = 0;
    const sources: Array<{ buffer: unknown; connect: ReturnType<typeof vi.fn>; start: ReturnType<typeof vi.fn>; onended: (() => void) | null }> = [];
    const ctx = {
      state: 'running' as AudioContextState,
      destination: {},
      resume: vi.fn(async () => {}),
      decodeAudioData: vi.fn(async () => ({ id: 'decoded' }) as unknown as AudioBuffer),
      createBufferSource: vi.fn(() => {
        const src = { buffer: null, onended: null, connect: vi.fn(), disconnect: vi.fn(), start: vi.fn(), stop: vi.fn() };
        sources.push(src);
        return src as unknown as AudioBufferSourceNode;
      }),
      createGain: vi.fn(() => ({ gain: { value: 1 }, connect: vi.fn(), disconnect: vi.fn() }) as unknown as GainNode),
    };
    const fetchMock = vi.fn(async () => ({ ok: true, arrayBuffer: async () => new ArrayBuffer(4) }));
    vi.stubGlobal('AudioContext', vi.fn(function FakeAudioContextCtor() { return ctx; }));
    vi.stubGlobal('fetch', fetchMock);

    await preloadSoundUrl('/assets/sounds/stone4.wav');
    previewStoneSound('stone4');
    expect(sources).toHaveLength(1);
    expect(sources[0].start).toHaveBeenCalledWith(0);
    expect(audioInstances).toHaveLength(0);

    previewStoneSound('random');
    expect(fetchMock.mock.calls.map((c) => c[0])).toEqual(expect.arrayContaining([
      '/assets/sounds/stone1.wav',
      '/assets/sounds/stone2.wav',
      '/assets/sounds/stone3.wav',
      '/assets/sounds/stone4.wav',
      '/assets/sounds/stone5.wav',
    ]));
  });
});
