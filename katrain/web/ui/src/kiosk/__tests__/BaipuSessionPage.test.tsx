import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Routes, Route } from 'react-router-dom';
import BaipuSessionPage from '../pages/BaipuSessionPage';
import type { BaipuStep } from '../../api/baipuApi';

/**
 * 屏 17 · 摆谱进行中 —— **行为 / 调用级**的单测(谁被导航到哪、发没发哪个请求、屏上说了哪句)。
 * ⚠️ jsdom 没有布局引擎:右栏装不装得下、动作区贴不贴底,判据在 `tests/kiosk-shell-scroll.spec.ts`。
 */

const mockNavigate = vi.fn();
vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual('react-router-dom');
  return { ...actual, useNavigate: () => mockNavigate };
});

// 摆谱缓存按身份分区(kioskActivityStorage,develop 2026-09):真用户的键带 `:<uuid>` 后缀。
vi.mock('../../context/AuthContext', () => ({
  useAuth: () => ({ user: { uuid: 'u1' }, isGuest: false, isLoading: false }),
}));
const key = (k: string) => `${k}:u1`;

const { historyOpen, historySave, historyResolve, historyState } = vi.hoisted(() => ({
  historyOpen: vi.fn(), historySave: vi.fn(), historyResolve: vi.fn(), historyState: {} as Record<string, unknown>,
}));
vi.mock('../hooks/useBaipuSessionHistory', () => ({ useBaipuSessionHistory: () => ({
  sgf: '(;SZ[19];B[pd];W[dp])', name: '三星杯', loading: false, error: null, record: null,
  saving: false, saveError: null, historyId: null, ...historyState, open: historyOpen, save: historySave, resolve: historyResolve,
}) }));

const { baipuLoad, baipuCapture } = vi.hoisted(() => ({ baipuLoad: vi.fn(), baipuCapture: vi.fn() }));
vi.mock('../../api/baipuApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/baipuApi')>();
  return { ...actual, BaipuAPI: { ...actual.BaipuAPI, load: baipuLoad, capture: baipuCapture } };
});

const { ledPoint, ledPoints, ledClear } = vi.hoisted(() => ({ ledPoint: vi.fn(), ledPoints: vi.fn(), ledClear: vi.fn() }));
vi.mock('../../api/ledApi', () => ({
  LedAPI: {
    point: ledPoint,
    points: ledPoints,
    clear: ledClear,
  },
}));

// 三路判据:`vis.status` 为 null = 没有 VisionProvider = 手动兜底;给了就绪状态 = 摄像头态。
// 识别 IO 层(`usePhysicalBaipu`)的规则由它自己的单测管,这里只换成一个可控的读数,并记下页面喂给它什么。
const { vis, phys, quickAnalyze, soundPlay } = vi.hoisted(() => ({
  vis: { status: null as null | { enabled: boolean; recognitionReady: boolean }, loaded: true },
  phys: { state: {} as Record<string, unknown>, opts: null as null | Record<string, unknown> & { onMatched: () => void } },
  quickAnalyze: vi.fn(),
  soundPlay: vi.fn(),
}));
vi.mock('../context/VisionContext', () => ({
  useOptionalVision: () => (vis.status ? { visionStatus: vis.status, loaded: vis.loaded } : null),
}));
vi.mock('../../hooks/useSound', () => ({ useSound: () => ({ play: soundPlay }) }));
vi.mock('../hooks/useVisionSync', () => ({
  useVisionSync: () => ({ syncEvents: [], latestEvent: null, setupProgress: null, isSetupComplete: false, connected: true }),
}));
vi.mock('../hooks/usePhysicalBaipu', () => ({
  usePhysicalBaipu: (o: typeof phys.opts) => { phys.opts = o; return phys.state; },
}));
vi.mock('../../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api')>();
  return { ...actual, API: { ...actual.API, quickAnalyze } };
});

const move = (i: number, row: number, col: number, color: 'B' | 'W'): BaipuStep => ({
  kind: 'move', move_index: i, property: color, row, col, color, removed: [], board_hash: `h${i}`,
});
const STEPS: BaipuStep[] = [move(0, 3, 15, 'B'), move(1, 15, 3, 'W')];
const META = { player_black: '申真谞', player_white: '柯洁', handicap: 0, komi: 7.5, ruleset: 'chinese', result: 'W+R' };

it('uses raw SGF professional ranks in independent spans', async () => {
  baipuLoad.mockResolvedValue({ board_size: 19, steps: STEPS, meta: { ...META, player_black_rank: '9p', player_white_rank: '职业九段' } });
  renderPage(); expect(await screen.findByText('9p')).toHaveClass('kiosk-player-rank');
  expect(screen.getByText('职业九段')).toHaveClass('kiosk-player-rank');
  expect(screen.getByTitle('申真谞')).not.toContainElement(screen.getByText('9p'));
});

it('手数按钮按需开关棋盘上的手数号，不标待摆点且提子后清除旧手数', async () => {
  baipuLoad.mockResolvedValue({
    board_size: 19,
    meta: META,
    steps: [move(0, 3, 15, 'B'), { ...move(1, 0, 0, 'W'), removed: [{ row: 3, col: 15 }] }, move(2, 15, 3, 'B')],
  });
  renderPage(false);
  await screen.findByTestId('baipu-pcard');
  await confirmInitialEntry();

  const toggle = screen.getByRole('button', { name: '手数' });
  expect(toggle).toHaveAttribute('aria-pressed', 'false');
  expect(document.querySelectorAll('.gob .num')).toHaveLength(0);

  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute('aria-pressed', 'true');
  // 第 1 手还没确认落子（只是待摆点），盘上还没有任何手数号
  expect(document.querySelectorAll('.gob .num')).toHaveLength(0);

  fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
  await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 3 手'));
  expect(document.querySelector('.gob .num[data-at="Q16"]')).toHaveTextContent('1');
  expect(document.querySelector('.gob .num[data-at="A19"]')).toBeNull();

  // 第 2 手提掉了第 1 手的 Q16，确认并移除后只留 2 号
  fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
  fireEvent.click(await screen.findByRole('button', { name: '已移除 1 子' }));
  await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 3 / 3 手'));
  expect(document.querySelector('.gob .num[data-at="Q16"]')).toBeNull();
  expect(document.querySelector('.gob .num[data-at="A19"]')).toHaveTextContent('2');

  fireEvent.click(toggle);
  expect(toggle).toHaveAttribute('aria-pressed', 'false');
  expect(document.querySelectorAll('.gob .num')).toHaveLength(0);
});

const renderPage = (collect = false) =>
  render(
    <MemoryRouter initialEntries={['/kiosk/baipu/session/g1']}>
      <Routes>
        <Route path="/kiosk/baipu/session/:source" element={<BaipuSessionPage collect={collect} />} />
      </Routes>
    </MemoryRouter>,
  );

const confirmInitialEntry = async () => {
  const button = screen.queryByRole('button', { name: '盘面已摆对' });
  if (button) fireEvent.click(button);
  await waitFor(() => expect(screen.queryByTestId('baipu-capture-pending')).toBeNull());
};

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  for (const name of Object.keys(historyState)) delete historyState[name];
  historyOpen.mockImplementation(async (total: number) => ({ k: JSON.parse(localStorage.getItem(key('baipu:progress:g1')) ?? '{"k":0}').k, total }));
  historySave.mockImplementation(async (k: number) => { localStorage.setItem(key('baipu:progress:g1'), JSON.stringify({ k })); });
  historyResolve.mockResolvedValue(null);
  Element.prototype.scrollIntoView = vi.fn();   // jsdom 缺口,不是产品要绕的东西
  localStorage.setItem(key('baipu:sgf:g1'), JSON.stringify({ id: 'g1', name: '三星杯', sgf: '(;SZ[19];B[pd];W[dp])', savedAt: 1 }));
  baipuLoad.mockResolvedValue({ board_size: 19, steps: STEPS, meta: META });
  baipuCapture.mockResolvedValue({ kind: 'disabled' });
  ledPoint.mockResolvedValue({ ok: true, connected: true });
  ledPoints.mockResolvedValue({ ok: true, connected: true });
  ledClear.mockResolvedValue({ ok: true, connected: true });
  vis.status = null;
  vis.loaded = true;
  phys.opts = null;
  phys.state = {
    phase: 'await', reason: null, missing: [], extra: [], wrong: null, stuck: false, ledOk: true,
    relight: vi.fn(), recheck: vi.fn(),
  };
});

describe('屏 17 摆谱 · 出口都回棋谱屏(K1)', () => {
  // `/kiosk/baipu` 那一页没有页控条、不在 Dock 词典里 ⇒ 盒上进去就出不来。
  it('退出确认里按「退出」回 /kiosk/kifu', async () => {
    renderPage();
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: /棋谱/ }));
    fireEvent.click(screen.getByTestId('baipu-exit-confirm-action'));
    expect(mockNavigate).toHaveBeenCalledWith('/kiosk/kifu');
  });

  it('读谱失败时页控条返回回 /kiosk/kifu', async () => {
    baipuLoad.mockRejectedValue(new Error('baipu/load failed 422: bad'));
    renderPage();
    await screen.findByTestId('baipu-load-error');
    fireEvent.click(screen.getByRole('button', { name: /棋谱/ }));
    expect(mockNavigate).toHaveBeenCalledWith('/kiosk/kifu');
  });

  it('采集机摆完按「完成」回 /kiosk/kifu,并保留完成的进度', async () => {
    renderPage(true);
    await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手'));
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(screen.getByTestId('baipu-pcard')).toHaveAttribute('data-mood', 'done'));
    fireEvent.click(await screen.findByRole('button', { name: '完成' }));
    expect(mockNavigate).toHaveBeenCalledWith('/kiosk/kifu');
    expect(JSON.parse(localStorage.getItem(key('baipu:progress:g1'))!)).toMatchObject({ k: 2 });
  });
});

describe('屏 17 摆谱 · 上线态不拍照(K4,Fan 2026-09-14)', () => {
  it('摆完才在电子棋盘中央显示谱中结果', async () => {
    renderPage(false);
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    expect(screen.queryByTestId('baipu-final-result')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    expect(screen.queryByTestId('baipu-final-result')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    expect(await screen.findByTestId('baipu-final-result')).toHaveTextContent('白棋中盘胜');
  });

  it('棋谱没有记录结果时只说明缺少结果', async () => {
    baipuLoad.mockResolvedValue({ board_size: 19, steps: STEPS, meta: { ...META, result: '' } });
    renderPage(false);
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    expect(await screen.findByTestId('baipu-final-result')).toHaveTextContent('谱里没写结果');
  });

  it('中文棋谱结果也转成界面语言的对弈终局文案', async () => {
    baipuLoad.mockResolvedValue({ board_size: 19, steps: STEPS, meta: { ...META, result: '白中盘胜' } });
    renderPage(false);
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    expect(await screen.findByTestId('baipu-final-result')).toHaveTextContent('白棋中盘胜');
  });

  it('确认落子只推进:一次 /capture 都不发(开局帧也不拍),屏上没有「帧 / 拍照」', async () => {
    renderPage(false);
    await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手'));
    expect(baipuCapture).not.toHaveBeenCalled();
    expect(screen.getByTestId('baipu-player-black')).toHaveTextContent('申真谞');
    expect(screen.queryByTestId('baipu-led-fold')).toBeNull();
    expect(screen.queryByTestId('baipu-cam-fold')).toBeNull();
    // 「摄像头」可以出现 —— 手动兜底要说清为什么没用它;不许出现的是拍照那一族。
    expect(screen.getByTestId('baipu-session-page').textContent).not.toMatch(/帧|拍照/);
  });

  it('提子那一手:「已移除」之后照样只推进,不拍照', async () => {
    baipuLoad.mockResolvedValue({
      board_size: 19, meta: META,
      steps: [move(0, 3, 15, 'B'), { ...move(1, 0, 0, 'W'), removed: [{ row: 3, col: 15 }] }],
    });
    renderPage(false);
    await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手'));
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(screen.getByTestId('baipu-pcard')).toHaveAttribute('data-mood', 'removal'));
    fireEvent.click(screen.getByRole('button', { name: '已移除 1 子' }));
    await waitFor(() => expect(screen.getByTestId('baipu-pcard')).toHaveAttribute('data-mood', 'done'));
    expect(baipuCapture).not.toHaveBeenCalled();
  });

  it('采集态一个字没变:开局帧照拍,确认落子发 /capture', async () => {
    baipuCapture.mockResolvedValue({ kind: 'ok', result: { ok: true, path: '/c/g1/frame_001.jpg' } });
    renderPage(true);
    await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    await waitFor(() => expect(baipuCapture).toHaveBeenCalledWith(expect.objectContaining({ move_index: -1 })));
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(baipuCapture).toHaveBeenCalledWith(expect.objectContaining({ move_index: 0 })));
    expect(screen.getByTestId('baipu-cam-fold')).toBeInTheDocument();
  });
});

describe('屏 17 摆谱 · 只摆 19 路(K2)', () => {
  // 实体盘和灯阵都是 19 路。13 路的行列发给灯,会亮在实体盘左上角那一块 —— 每一颗都错位。
  it('13 路的谱:说清摆不了、一颗灯都不点,并从「最近摆过」和本地缓存里拿掉', async () => {
    localStorage.setItem(key('baipu:recent'), JSON.stringify([
      { id: 'g1', name: '三星杯', savedAt: 1 }, { id: 'other', name: '别的', savedAt: 1 },
    ]));
    localStorage.setItem(key('baipu:progress:g1'), JSON.stringify({ k: 0, frames: 0, updatedAt: 1 }));
    baipuLoad.mockResolvedValue({ board_size: 13, steps: [move(0, 3, 3, 'B')], meta: META });
    renderPage();
    expect(await screen.findByText('这是 13 路的谱，摆不了')).toBeInTheDocument();
    expect(ledPoint).not.toHaveBeenCalled();
    expect(localStorage.getItem(key('baipu:sgf:g1'))).toBeNull();
    expect(localStorage.getItem(key('baipu:progress:g1'))).toBeNull();
    expect(JSON.parse(localStorage.getItem(key('baipu:recent'))!)).toEqual([{ id: 'other', name: '别的', savedAt: 1 }]);
    fireEvent.click(screen.getByRole('button', { name: /棋谱/ }));
    expect(mockNavigate).toHaveBeenCalledWith('/kiosk/kifu');
  });
});

describe('屏 17 摆谱 · 手动兜底(摄像头用不了,稿 17d)', () => {
  it('临时露出「确认落子」并写明原因;试下灰着说为什么;没有「完成」;摆完保留完成进度', async () => {
    renderPage(false);
    await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    expect(screen.getByTestId('baipu-pcard')).toHaveTextContent('没接摄像头 —— 摆好后按「确认落子」');
    expect(screen.queryByTestId('baipu-led-fold')).toBeNull();
    const tryBtn = screen.getByRole('button', { name: '试下' });
    expect(tryBtn).toBeDisabled();
    expect(tryBtn).toHaveAttribute('title', '摄像头没在识别');
    expect(screen.queryByRole('button', { name: '完成' })).toBeNull();
    expect(phys.opts?.enabled).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手'));
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(screen.getByTestId('baipu-pcard')).toHaveAttribute('data-mood', 'done'));
    expect(JSON.parse(localStorage.getItem(key('baipu:progress:g1'))!)).toMatchObject({ k: 2 });
  });
});

describe('屏 17 摆谱 · 摄像头态(Fan 2026-09-23:不用每步按确认)', () => {
  beforeEach(() => { vis.status = { enabled: true, recognitionReady: true }; });

  it('首次摄像头状态未返回时不先亮灯,也不短暂露出手动确认', async () => {
    vis.status = { enabled: false, recognitionReady: false };
    vis.loaded = false;
    renderPage(false);
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    expect(ledPoint).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: '确认落子' })).toBeNull();
  });

  it('没有确认键:动作区只有 撤回 / 试下 / AI支招;识别层拿到下一手(黑 = 1)', async () => {
    renderPage(false);
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    const names = screen.getAllByRole('button').map((b) => b.textContent);
    expect(names).not.toContain('确认落子');
    expect(screen.getByTestId('baipu-actions').textContent).toBe('撤回上一手试下AI支招');
    expect(screen.queryByTestId('baipu-pcard')).toBeNull();
    expect(screen.queryByTestId('baipu-led-fold')).toBeNull();
    expect(phys.opts).toMatchObject({ enabled: true, k: 0, paused: false, next: { row: 3, col: 15, color: 1 } });
    expect(document.querySelector('[data-stone="b"][data-at="Q16"]')).toBeInTheDocument();
    expect(document.querySelector('.gob .pending-ring--b')).toBeInTheDocument();
  });

  it('常态展示双方棋手卡并高亮当前方，不占位显示待摆说明和灯色图例', async () => {
    renderPage(false);
    const black = await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    const white = screen.getByTestId('baipu-player-white');
    expect(black).toHaveTextContent('申真谞');
    expect(black).toHaveAttribute('data-turn', 'true');
    expect(white).toHaveTextContent('柯洁');
    expect(white).toHaveAttribute('data-turn', 'false');
    expect(screen.queryByTestId('baipu-pcard')).toBeNull();
    expect(screen.queryByTestId('baipu-led-fold')).toBeNull();
    act(() => phys.opts!.onMatched());
    await waitFor(() => expect(white).toHaveAttribute('data-turn', 'true'));
    expect(black).toHaveAttribute('data-turn', 'false');
  });

  it('摄像头认到 → 推进一手;撤回立刻生效、不弹框', async () => {
    renderPage(false);
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    act(() => phys.opts!.onMatched());
    await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手'));
    expect(soundPlay).toHaveBeenCalledExactlyOnceWith('stone');
    expect(document.querySelector('[data-stone="w"][data-at="D4"]')).toBeInTheDocument();
    expect(document.querySelector('.gob .pending-ring--w')).toBeInTheDocument();
    expect(document.querySelectorAll('.gob .pending-ring')).toHaveLength(1);
    expect(document.querySelector('.gob .mark')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '撤回上一手' }));
    expect(screen.queryByTestId('baipu-undo-confirm')).toBeNull();
    await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 1 / 2 手'));
  });

  it('放错:pcard 说应该在哪、蓝灯那颗是哪;盘上圈出该拿走的', async () => {
    phys.state = { ...phys.state, phase: 'setup', reason: 'wrong', wrong: [4, 15], extra: [[4, 15, 1]] };
    renderPage(false);
    await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    expect(screen.getByTestId('baipu-pcard')).toHaveAttribute('data-mood', 'setup');
    expect(screen.getByTestId('baipu-pcard')).toHaveTextContent('放错了 · 应该在 Q16');
    expect(screen.getByTestId('baipu-pcard')).toHaveTextContent('把蓝灯那颗(Q15)拿起来，放到 Q16');
    expect(document.querySelectorAll('.gob .remove')).toHaveLength(1);
  });

  it('setup 卡住 10 s → 重新校对权威盘面，可显式改用手动', async () => {
    phys.state = { ...phys.state, phase: 'setup', reason: 'entry', stuck: true };
    renderPage(false);
    await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '重新识别盘面' }));
    expect(phys.state.recheck).toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '改用手动确认' }));
    expect(phys.opts?.enabled).toBe(false);
    expect(screen.getByRole('button', { name: '盘面已摆对' })).toBeEnabled();
  });

  it('试下是开关:按下暂停识别,撤回和 AI支招灰掉;再按一次恢复', async () => {
    renderPage(false);
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    act(() => phys.opts!.onMatched());
    await waitFor(() => expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手'));
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    expect(screen.getByRole('button', { name: '试下' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByTestId('baipu-pcard')).toHaveTextContent('试下中 · 摄像头暂停识别');
    expect(phys.opts?.paused).toBe(true);
    expect(screen.getByRole('button', { name: '撤回上一手' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'AI支招' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    expect(phys.opts?.paused).toBe(false);
  });

  it('AI 支招:候选三行借灯图例的位置,识别暂停,候选点交给识别层点白灯', async () => {
    quickAnalyze.mockResolvedValue({ moveInfos: [{ move: 'D4', winrate: 0.524, scoreLead: 0.9 }] });
    renderPage(false);
    await screen.findByTestId('baipu-player-black'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: 'AI支招' }));
    await waitFor(() => expect(screen.getByTestId('baipu-hint-fold')).toHaveTextContent('1 · D4胜率 52.4% · 目差 +0.9'));
    expect(screen.queryByTestId('baipu-led-fold')).toBeNull();
    expect(phys.opts).toMatchObject({ paused: true, hintLeds: [{ row: 15, col: 3, color: 'hint' }] });
    expect(document.querySelectorAll('.gob .hint')).toHaveLength(1);
  });
});

describe('ordered physical actions and durable completed cursor', () => {
  it('opens history only after authoritative load succeeds and saves the final completed cursor', async () => {
    renderPage(); await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    expect(historyOpen).toHaveBeenCalledWith(2);
    expect(historySave).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(historySave).toHaveBeenCalledWith(1));
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await waitFor(() => expect(historySave).toHaveBeenCalledWith(2));
  });
  it('does not open history or light the board after a failed load', async () => {
    baipuLoad.mockRejectedValue(new Error('bad record')); renderPage();
    await screen.findByTestId('baipu-load-error');
    expect(historyOpen).not.toHaveBeenCalled(); expect(ledPoint).not.toHaveBeenCalled();
  });
  it('manual replacement confirms old-stone removal, placement, then final removal before saving', async () => {
    baipuLoad.mockResolvedValue({ board_size: 19, meta: META, steps: [
      move(0, 3, 15, 'B'), { ...move(1, 3, 15, 'W'), pre_removed: [{ row: 3, col: 15 }], requires_placement: true, removed: [{ row: 3, col: 15 }] },
    ] });
    renderPage(); await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    expect(await screen.findByRole('button', { name: '已拿走旧子' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: '已拿走旧子' }));
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手');
    expect(historySave).not.toHaveBeenCalledWith(2);
    fireEvent.click(screen.getByRole('button', { name: '已移除 1 子' }));
    await waitFor(() => expect(historySave).toHaveBeenCalledWith(2));
  });
  it('clear does not timer-skip physical removal or capture before it settles', async () => {
    baipuLoad.mockResolvedValue({ board_size: 19, meta: META, steps: [move(0, 3, 15, 'B'),
      { kind: 'clear', move_index: 1, property: 'AE', row: null, col: null, color: null, requires_placement: false, removed: [{ row: 3, col: 15 }], board_hash: 'empty' },
    ] });
    renderPage(true); await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    await screen.findByRole('button', { name: '已移除 1 子' });
    await act(async () => { await new Promise(r => setTimeout(r, 550)); });
    expect(baipuCapture).not.toHaveBeenCalledWith(expect.objectContaining({ move_index: 1 }));
    fireEvent.click(screen.getByRole('button', { name: '已移除 1 子' }));
    await waitFor(() => expect(baipuCapture).toHaveBeenCalledWith(expect.objectContaining({ move_index: 1 })));
  });
  it('durable resume and restart can apply a lower cursor and restart saves zero', async () => {
    historyOpen.mockResolvedValue({ k: 1, total: 2 }); renderPage();
    await screen.findByTestId('baipu-resume');
    fireEvent.click(screen.getByTestId('baipu-resume-restart'));
    await waitFor(() => expect(historySave).toHaveBeenCalledWith(0));
  });
  it('conflict null resolution leaves cursor alone; a returned cursor requires board reconciliation', async () => {
    historyState.record = { sync_state: 'conflict', authority: 'local_cache' };
    renderPage(); await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
    fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
    fireEvent.click(screen.getByRole('button', { name: '使用云端进度' }));
    await waitFor(() => expect(historyResolve).toHaveBeenCalledWith('use_cloud'));
    expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手');
    historyResolve.mockResolvedValue({ k: 0, total: 2 });
    fireEvent.click(screen.getByRole('button', { name: '使用云端进度' }));
    expect(await screen.findByRole('button', { name: '盘面已摆对' })).toBeEnabled();
    expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 1 / 2 手');
  });
});

it('manual entry must be confirmed before the first placement or a no-action pass', async () => {
  baipuLoad.mockResolvedValue({ board_size: 19, meta: META, steps: [
    { kind: 'pass', move_index: 0, property: 'B', row: null, col: null, color: null, removed: [], requires_placement: false, board_hash: 'empty' },
    move(1, 3, 15, 'W'),
  ] });
  renderPage();
  expect(await screen.findByRole('button', { name: '盘面已摆对' })).toBeEnabled();
  await act(async () => { await new Promise(r => setTimeout(r, 550)); });
  expect(historySave).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '盘面已摆对' }));
  await waitFor(() => expect(historySave).toHaveBeenCalledWith(1));
});

it('waits for an in-flight cursor save before enabling exit', async () => {
  historyState.saving = true; renderPage(); await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
  fireEvent.click(screen.getByRole('button', { name: /返回棋谱/ }));
  expect(screen.getByTestId('baipu-exit-confirm-action')).toBeDisabled();
  expect(screen.getByTestId('baipu-exit-confirm')).toHaveTextContent('正在保存进度');
  expect(screen.getByTestId('baipu-exit-confirm')).not.toHaveTextContent('进度已经存下了');
});

it('offers retry for the current completed cursor and makes unsaved exit explicit', async () => {
  historyState.saveError = 'offline'; renderPage(); await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
  fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
  historySave.mockClear(); fireEvent.click(screen.getByRole('button', { name: '重试' }));
  await waitFor(() => expect(historySave).toHaveBeenCalledWith(1));
  fireEvent.click(screen.getByRole('button', { name: /返回棋谱/ }));
  expect(screen.getByTestId('baipu-exit-confirm-action')).toHaveTextContent('仍然退出');
  expect(screen.getByTestId('baipu-exit-confirm')).not.toHaveTextContent('进度已经存下了');
});

it('collection verifies empty entry and finishes its initial frame before allowing placement', async () => {
  let finish!: (value: { kind: 'disabled' }) => void;
  baipuCapture.mockImplementationOnce(() => new Promise(r => { finish = r; }));
  renderPage(true);
  await screen.findByRole('button', { name: '盘面已摆对' });
  expect(baipuCapture).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole('button', { name: '盘面已摆对' }));
  await waitFor(() => expect(baipuCapture).toHaveBeenCalledWith(expect.objectContaining({ move_index: -1 })));
  expect(screen.getByTestId('baipu-capture-pending')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: '确认落子' })).toBeNull();
  await act(async () => { finish({ kind: 'disabled' }); });
  expect(await screen.findByRole('button', { name: '确认落子' })).toBeEnabled();
});

it('undo of an unfinished replacement restores the last completed cursor without decrementing it', async () => {
  baipuLoad.mockResolvedValue({ board_size: 19, meta: META, steps: [move(0, 3, 15, 'B'),
    { ...move(1, 3, 15, 'W'), pre_removed: [{ row: 3, col: 15 }], requires_placement: true },
  ] });
  renderPage(); await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
  fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
  await screen.findByRole('button', { name: '已拿走旧子' });
  historySave.mockClear(); fireEvent.click(screen.getByRole('button', { name: '撤回上一手' }));
  fireEvent.click(screen.getByTestId('baipu-undo-confirm-action'));
  expect(screen.getByTestId('baipu-pagebar')).toHaveTextContent('第 2 / 2 手');
  expect(screen.getByRole('button', { name: '盘面已摆对' })).toBeEnabled();
  expect(historySave).not.toHaveBeenCalled();
});

it('drains page LED writes before capture and leaves capture LEDs under server ownership', async () => {
  let finishLed!: (value: { ok: boolean; connected: boolean }) => void;
  let finishCapture!: (value: { kind: 'disabled' }) => void;
  ledPoint.mockImplementationOnce(() => new Promise(r => { finishLed = r; }));
  baipuCapture.mockResolvedValueOnce({ kind: 'disabled' }).mockImplementationOnce(() => new Promise(r => { finishCapture = r; }));
  renderPage(true); await screen.findByTestId('baipu-pcard'); await confirmInitialEntry();
  await waitFor(() => expect(ledPoint).toHaveBeenCalledTimes(1));
  fireEvent.click(screen.getByRole('button', { name: '确认落子' }));
  await act(async () => { await new Promise(r => setTimeout(r, 20)); });
  expect(baipuCapture).toHaveBeenCalledTimes(1);
  await act(async () => { finishLed({ ok: true, connected: true }); });
  await waitFor(() => expect(baipuCapture).toHaveBeenCalledTimes(2));
  const clears = ledClear.mock.calls.length;
  await act(async () => { await new Promise(r => setTimeout(r, 20)); });
  expect(ledClear).toHaveBeenCalledTimes(clears);
  await act(async () => { finishCapture({ kind: 'disabled' }); });
});
