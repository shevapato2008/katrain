import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { ThemeProvider } from '@mui/material';
import type { GeometryLayout, GeometryStatus } from '../../api/geometryApi';
import { GeometryAPI } from '../../api/geometryApi';
import { kioskTheme } from '../theme';
import GeometryCalibrationScreen from '../components/vision/GeometryCalibrationScreen';

/**
 * 屏 26 棋盘标定。**2026-08-24 整份换口径**(文件也跟着组件从 `…Workspace` 改名)。
 *
 * 上一版 7 条断言的是 `phaseTitle` / `phaseHint` 那两块大字和一排 MUI Chip;
 * 这一轮它们换成了步骤清单 + 三格状态(同一份信息,分辨率更高)。
 * 每一条的**被测意图都还在**,只是问法换了 —— 逐条在注释里点名换的是哪一句。
 *
 * 布局事实一律不在这儿断言(jsdom 没有布局引擎):
 * 「右栏 460 摆不摆得下」「中段会不会滚」归 `tests/kiosk-shell-geometry.spec.ts`。
 */

const startCalibration = vi.fn();
const cancelCalibration = vi.fn();
const confirmExisting = vi.fn();
const relocate = vi.fn();
const recheckLighting = vi.fn();
const voiceSpeak = vi.fn();
const voiceStop = vi.fn();
let status: GeometryStatus;
let loaded = true;

vi.mock('../context/GeometryContext', () => ({
  useGeometry: () => ({
    status, loaded, startCalibration, cancelCalibration, confirmExisting, recheckLighting, relocate, refresh: vi.fn(),
  }),
}));

vi.mock('../hooks/useVoice', () => ({
  useVoice: () => ({ speak: voiceSpeak, stop: voiceStop }),
}));

vi.mock('../../api/geometryApi', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/geometryApi')>();
  return { ...actual, GeometryAPI: { ...actual.GeometryAPI, layout: vi.fn() } };
});

/**
 * 叠加层在 jsdom 里什么都画不出来(ResizeObserver 是空桩、getContext 返 null),
 * 所以这里只截下**屏幕交给它的那个模型函数** —— 坐标是纯计算,视口是造的输入,不是布局结论。
 */
const overlayBuilders = new Map<string, (v: { width: number; height: number }) => import('../components/vision/geometryOverlay').GeometryOverlayModel | null>();
vi.mock('../components/vision/CameraGeometryOverlay', () => ({
  default: ({ modelForViewport, label }: { modelForViewport: never; label: string }) => {
    overlayBuilders.set(label, modelForViewport);
    return null;
  },
}));

const screenTree = (allowExistingReuse?: boolean, t?: (key: string, fallback?: string) => string) => (
  <ThemeProvider theme={kioskTheme}>
    <MemoryRouter>
      <GeometryCalibrationScreen
        backLabel="设置" onBack={vi.fn()}
        title="棋盘标定" sub="先把棋盘清空 · 四角和天元共 5 个定位点"
        allowExistingReuse={allowExistingReuse}
        t={t}
      />
    </MemoryRouter>
  </ThemeProvider>
);
const renderScreen = (allowExistingReuse?: boolean) => render(screenTree(allowExistingReuse));

const steps = () => screen.getAllByTestId('calib-step');
const acts = () => screen.getByTestId('calib-actions');
const cells = () => Array.from(document.querySelectorAll('.kiosk-status__cell'))
  .map((c) => c.textContent ?? '');

describe('屏 26 棋盘标定', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(GeometryAPI.layout).mockReset();
    overlayBuilders.clear();
    loaded = true;
    status = {
      phase: 'required', session_calibrated: false, last_valid: false,
      capabilities: { camera_ready: true, led_ready: true, geometry_ready: false },
    };
    vi.mocked(GeometryAPI.layout).mockRejectedValue(new Error('geometry request failed 409'));
  });

  // ── 四步:曝光是独立的真实阶段 ─────────────────────────────────────────────

  /**
   * 🔴 稿子原来画五步(2026-09-24 已照实现改成四步),第 2 步「采集熄灯参考帧」对应 `dark_reference` ——
   * **全仓没有任何地方写入这个 phase**(只在两处「哪些算进行中」的常量集合里当摆设)。
   * 那件事确实在做,但是**每个锚点各一次**,不是一个有头有尾的阶段。
   * 画成一行只能在两种假话里挑一种,所以删掉、机制写进旁注。
   */
  it('四步包含曝光收敛并锁定，没有独立的「采集熄灯参考帧」', () => {
    renderScreen();
    expect(steps()).toHaveLength(4);
    expect(steps().map((s) => s.querySelector('.kiosk-row__t b')?.textContent)).toEqual([
      '等待棋盘稳定', '确认并锁定曝光', '定位棋盘', '生成空盘基线',
    ]);
    expect(screen.queryByText(/采集熄灯参考帧/)).toBeNull();
    // 旁注最多两行:「先熄灯再亮灯各拍一张」那句 Fan 2026-09-27 裁定删掉
    expect(screen.getByTestId('geometry-led-advisory').closest('p'))
      .not.toHaveTextContent('先熄灯拍一张');
  });

  it('标题旁说明按钮保留五点提示，关闭后返回标定屏', () => {
    renderScreen();
    fireEvent.click(screen.getByRole('button', { name: '标定说明' }));
    expect(screen.getByRole('dialog')).toHaveTextContent('四角和天元共 5 个定位点');
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '知道了' }));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('没在跑的时候第 1 步是「进行中」—— 清空棋盘本来就是按下之前要做的', () => {
    renderScreen();
    expect(steps()[0]).toHaveAttribute('data-state', 'now');
    expect(steps()[1]).toHaveAttribute('data-state', 'todo');
  });

  it('五点定位时:前两步完成、第 3 步在跑,只展示总进度', () => {
    status = {
      ...status, phase: 'flashing_corners',
      progress: { current: 3, total: 5 },
      detected_anchors: Array.from({ length: 3 }, (_, i) => ({ row: i, col: i, x: 0, y: 0, color: 'green' })),
    };
    renderScreen();
    expect(steps().map((s) => s.getAttribute('data-state'))).toEqual(['done', 'done', 'now', 'todo']);
    expect(steps()[2]).toHaveTextContent('定位棋盘');
    expect(steps()[2].querySelector('em')).toBeNull();
    expect(screen.getByTestId('calib-cap')).toHaveTextContent('3 / 5');
    expect(screen.getByTestId('calib-preview-state')).toHaveTextContent('正在标定');
  });

  /**
   * 老版本没有 stopped_phase 时，锚点计数仍能确定四角 / 星位 / 基线的断点。
   */
  it('旧响应失败:由已定位的锚点数确定断点,之前的步骤保持「完成」', () => {
    status = {
      ...status, phase: 'failed', error: 'anchor_not_found:3,15',
      detected_anchors: Array.from({ length: 3 }, (_, i) => ({ row: i, col: i, x: 0, y: 0, color: 'green' })),
    };
    renderScreen();
    // 3 个 ⇒ 曝光已锁、断在五点定位那一步
    expect(steps().map((s) => s.getAttribute('data-state'))).toEqual(['done', 'done', 'bad', 'todo']);
  });

  it('服务端 stopped_phase 比错误字串和已定位点数更权威', () => {
    status = {
      ...status, phase: 'failed', stopped_phase: 'converging_exposure',
      error: 'anchor_not_found:9,9',
      detected_anchors: Array.from({ length: 5 }, (_, i) => ({ row: i, col: i, x: 0, y: 0, color: 'green' })),
    };
    renderScreen();
    expect(steps().map((s) => s.getAttribute('data-state'))).toEqual(['done', 'bad', 'todo', 'todo']);
    expect(screen.getByTestId('calib-cap')).toHaveTextContent('停在第 2 步');
  });

  it.each([2, 5])('等待重新稳定时保留 %i 个锚点所在的步骤', (count) => {
    status = {
      ...status, phase: 'waiting_stable',
      detected_anchors: Array.from({ length: count }, (_, i) => ({ row: i, col: i, x: 0, y: 0, color: 'green' })),
    };
    renderScreen();
    const currentStep = count === 5 ? 3 : 2;
    expect(steps().map((s) => s.getAttribute('data-state'))).toEqual(
      steps().map((_s, i) => i < currentStep ? 'done' : i === currentStep ? 'now' : 'todo'),
    );
  });

  it.each(['failed', 'cancelled'] as const)('%s 后已有锚点的说明提示重新开始，不说继续标定', (phase) => {
    status = {
      ...status, phase,
      detected_anchors: Array.from({ length: 3 }, (_, i) => ({ row: i, col: i, x: 0, y: 0, color: 'green' })),
    };
    renderScreen();
    expect(screen.getByTestId('calib-cap')).toHaveTextContent('标定已停止，请重新开始');
    expect(screen.getByTestId('calib-cap')).not.toHaveTextContent('继续标定');
  });

  // ── 诊断,不是「重试」 ─────────────────────────────────────────────────────

  /** 上一版这条测的是同一张卡,`data-testid` 一字未改。 */
  it('失败给的是点名到具体点位的诊断,不是一颗光秃秃的重试键', () => {
    status = { ...status, phase: 'failed', error: 'anchor_not_found:3,15' };
    renderScreen();
    const card = screen.getByTestId('geometry-diagnostic-card');
    expect(card).toHaveTextContent('没找到 Q16 这个点的灯');
    expect(card).toHaveTextContent('压着一颗子');
    // 屏上不许出现一颗只写「重试」的键
    expect(screen.queryByRole('button', { name: '重试' })).toBeNull();
    // 而那句「失败时给诊断不给重试」的预告在诊断真在场时会自我指涉 ⇒ 不再说
    expect(screen.queryByText(/失败时给/)).toBeNull();
  });

  it.each(['led_clear_failed', 'led_show_failed'])('五点定位的 %s 未显示五点完成', (error) => {
    status = {
      ...status, phase: 'failed', stopped_phase: 'verifying', error,
      progress: { current: 0, total: 5 }, detected_anchors: [],
    };
    renderScreen();
    expect(steps().map((s) => s.getAttribute('data-state'))).toEqual(['done', 'done', 'bad', 'todo']);
    expect(screen.getByTestId('geometry-diagnostic-card')).toHaveTextContent('检查灯带和摄像头的接线');
    expect(screen.getByTestId('geometry-diagnostic-card')).not.toHaveTextContent('前面五个点都找到了');
    expect(screen.queryByText('5 / 5 已定位')).toBeNull();
  });

  it('几何失效(degraded)走同一张诊断卡,不另开一种形状', () => {
    status = { ...status, phase: 'degraded' };
    renderScreen();
    expect(screen.getByTestId('geometry-diagnostic-card')).toHaveTextContent('棋盘和上次标定的位置对不上了');
  });

  /** LED 那条硬规矩**永远在**,不因为屏上正在发生什么而消失。 */
  it('LED 只在按下之后才亮 —— 这句话在任何状态下都在', () => {
    renderScreen();
    expect(screen.getByTestId('geometry-led-advisory')).toHaveTextContent('不会自动点亮 LED');
    status = { ...status, phase: 'failed', error: 'x' };
    renderScreen();
    expect(screen.getAllByTestId('geometry-led-advisory')[1]).toHaveTextContent('不会自动点亮 LED');
  });

  // ── 三格状态 ───────────────────────────────────────────────────────────────

  /**
   * 🔴 `DEFAULT_STATUS` 的三个 capability 全是 `false` —— 还没问过服务端就画,
   * 会在「还没读到」的时候说「未连接」。**还没读到 ≠ 读到了没连上**(G8)。
   */
  it('还没读到状态时三格全是「—」,不说「未连接」', () => {
    loaded = false;
    status = { ...status, capabilities: { camera_ready: false, led_ready: false, geometry_ready: false } };
    renderScreen();
    expect(cells()).toEqual(['摄像头—', '标定—', 'LED未确认']);
    expect(screen.queryByText('未连接')).toBeNull();
    expect(within(acts()).getByRole('button', { name: '重新开始标定 · 正在读取设备状态' })).toBeDisabled();
  });

  it('读到了才说连没连上', () => {
    status = { ...status, capabilities: { camera_ready: true, led_ready: false, geometry_ready: false } };
    renderScreen();
    expect(cells()[0]).toContain('已连接');
    expect(cells()[2]).toContain('未连接');
  });

  it('LED 那一格显示 Board A 连接确认', () => {
    // 照该文件写法:改模块级 status(beforeEach 里 led_ready 已是 true),再无参 renderScreen();`cells()` 取三格文字
    renderScreen();
    expect(cells()).toContain('LED已连接');
    expect(cells().some((c) => c.includes('就绪'))).toBe(false);
  });

  it('LED未知时不显示绿色连接，无法开始标定', () => {
    status = { ...status, capabilities: { camera_ready: true, led_ready: null, geometry_ready: false } };
    renderScreen();
    expect(cells()).toContain('LED未确认');
    expect(screen.getByRole('button', { name: '重新开始标定 · LED 未确认' })).toBeDisabled();
  });

  // ── 标定质量:不许把「不知道」画成「满分」 ─────────────────────────────────

  /**
   * 🔴 上一版是 `metrics.inlier_count ?? 13` / `rms_residual ?? 0` ——
   * **后端没给这个数的时候它编一个满分出来**(13/13、0.000 px 读起来就是「完美」)。
   * 规范 §14:值写「—」不写 0。
   */
  it('后端整个没给 metrics:不编一个 5/5 出来', () => {
    status = { ...status, phase: 'ready', session_calibrated: true, last_valid: true };
    renderScreen();
    expect(steps()[3].querySelector('em')).toBeNull();
    expect(steps()[3]).not.toHaveTextContent('5 / 5');
    expect(steps()[3]).toHaveAttribute('data-state', 'plain'); // 中性,不是 done —— 不知道不是满分
  });

  it('给了 metrics 但字段是空的:一样不敢标绿', () => {
    status = {
      ...status, phase: 'ready', session_calibrated: true, last_valid: true,
      metrics: {} as Record<string, never>,
    };
    renderScreen();
    expect(steps()[3].querySelector('em')).toBeNull();
    expect(steps()[3]).toHaveAttribute('data-state', 'plain');
  });

  it('不足 5 点时 tag 转琥珀并把数写出来', () => {
    status = {
      ...status, phase: 'ready', session_calibrated: true, last_valid: true,
      metrics: { inlier_count: 4, rms_residual: 0.4213, max_residual: 0.9077 },
    };
    renderScreen();
    expect(steps()[3].querySelector('em')).toBeNull();
    expect(steps()[3]).toHaveAttribute('data-state', 'warn');
    expect(within(steps()[3]).getByText('完成 · 4 / 5')).toBeInTheDocument();
  });

  // ── 两颗键 ─────────────────────────────────────────────────────────────────

  it('从没标定过:不摆那颗永远按不亮的「沿用上次标定」,主行动独占一行', () => {
    renderScreen();
    expect(within(acts()).queryByRole('button', { name: '沿用上次标定' })).toBeNull();
    expect(within(acts()).getAllByRole('button')).toHaveLength(1);
  });

  it('有上一次可沿用:两颗都在,按下去走 confirmExisting', async () => {
    status = { ...status, last_valid: true };
    renderScreen();
    fireEvent.click(within(acts()).getByRole('button', { name: '沿用上次标定' }));
    await waitFor(() => expect(confirmExisting).toHaveBeenCalled());
  });

  it('禁用沿用时隐藏沿用操作，仍可标定和返回', () => {
    status = { ...status, last_valid: true };
    renderScreen(false);

    expect(cells()).toContain('标定未标定');
    expect(cells()).not.toContain('标定待确认');
    expect(screen.queryByRole('button', { name: '沿用上次标定' })).toBeNull();
    expect(within(acts()).getByRole('button', { name: '重新开始标定' })).toBeEnabled();
    expect(screen.getByRole('button', { name: /设置/ })).toBeEnabled();
    expect(confirmExisting).not.toHaveBeenCalled();
  });

  it('禁用沿用且本次未标定时，不显示沿用提示或对齐外框', () => {
    status = { ...status, phase: 'degraded', last_valid: true };
    renderScreen(false);

    expect(screen.queryByText(/「沿用上次标定」此刻按不了/)).toBeNull();
    expect(within(acts()).queryByRole('button', { name: /对齐外框/ })).toBeNull();
  });

  it.each(['degraded', 'cancelled', 'failed'] as const)('禁用沿用但本次标定成功后 %s 仍可对齐外框', (phase) => {
    status = { ...status, phase, last_valid: true, session_calibrated: true };
    renderScreen(false);

    expect(within(acts()).getByRole('button', { name: /对齐外框/ })).toBeEnabled();
  });

  it('取消之后「沿用上次标定」可以按', () => {
    status = { ...status, phase: 'cancelled', last_valid: true };
    renderScreen();
    expect(within(acts()).getByRole('button', { name: '沿用上次标定' })).toBeEnabled();
  });

  it('漂移失效时按不了,而且屏上说得出为什么', () => {
    status = { ...status, phase: 'degraded', last_valid: true };
    renderScreen();
    expect(within(acts()).getByRole('button', { name: '沿用上次标定' })).toBeDisabled();
    expect(screen.getByText(/棋盘挪动过/)).toBeInTheDocument();
  });

  it('degraded 时出现「对齐外框」,点它调 relocate', async () => {
    relocate.mockResolvedValue(undefined);
    status = { ...status, phase: 'degraded', last_valid: true };
    renderScreen();
    fireEvent.click(within(acts()).getByRole('button', { name: /对齐外框/ }));
    await waitFor(() => expect(relocate).toHaveBeenCalledTimes(1));
  });

  it('ready 时不出现「对齐外框」—— 没坏就不给修的键', () => {
    status = {
      ...status, phase: 'ready', session_calibrated: true, last_valid: true,
      capabilities: { ...status.capabilities, geometry_ready: true },
    };
    renderScreen();
    expect(screen.queryByRole('button', { name: /对齐外框/ })).toBeNull();
  });

  // degraded 与 failed 各一条:这两态的诊断卡原本就被占着,失败原因最容易被它盖掉
  it.each(['degraded', 'failed'] as const)('%s 下对齐外框失败,屏上给原因,不被原来那张诊断卡盖掉', async (phase) => {
    relocate.mockRejectedValue(new Error('geometry relocate failed 400: no_board_detected'));
    status = {
      ...status, phase, last_valid: true,
      error: phase === 'failed' ? 'anchor_not_found:3,15' : 'board_moved',
    };
    renderScreen();
    fireEvent.click(within(acts()).getByRole('button', { name: /对齐外框/ }));
    expect(await screen.findByText(/找不到棋盘外框/)).toBeInTheDocument();
  });

  /**
   * 🔴 Fix round 1:`actionError`(「沿用上次标定」失败留下的)只在 `start()` / `reuseExisting()`
   * 里清,`handleRelocate` 没碰它 —— 沿用失败之后再按「对齐外框」并成功,诊断链条会落到
   * 那条陈旧的 `actionError` 上,「健康状态不给诊断」这句话就不成立了。
   */
  it('沿用失败留下的诊断卡,对齐外框成功之后要跟着清掉', async () => {
    status = { ...status, phase: 'cancelled', last_valid: true };
    confirmExisting.mockRejectedValue(new Error('沿用失败'));
    renderScreen();
    fireEvent.click(within(acts()).getByRole('button', { name: '沿用上次标定' }));
    expect(await screen.findByText('沿用失败')).toBeInTheDocument();

    relocate.mockResolvedValue(undefined);
    fireEvent.click(screen.getByTestId('calib-relocate'));
    await waitFor(() => expect(screen.queryByText('沿用失败')).toBeNull());
  });

  /** 反方向(第 2 轮):对齐失败的卡排在诊断链最前,之后按「重新开始标定」失败时新错误不许被它盖住。 */
  it('对齐外框失败之后再按重新开始标定并失败,屏上说的是这一次的错', async () => {
    status = { ...status, phase: 'cancelled', last_valid: true };
    relocate.mockRejectedValue(new Error('geometry relocate failed 400: no_board_detected'));
    renderScreen();
    fireEvent.click(screen.getByTestId('calib-relocate'));
    expect(await screen.findByText(/找不到棋盘外框/)).toBeInTheDocument();

    startCalibration.mockRejectedValue(new Error('启动被拒'));
    fireEvent.click(within(acts()).getByRole('button', { name: '重新开始标定' }));
    expect(await screen.findByText('启动被拒')).toBeInTheDocument();
    expect(screen.queryByText(/找不到棋盘外框/)).toBeNull();
  });

  /**
   * 🔴 运行中稿子那两颗键**一颗都不成立**:「沿用上次标定」服务端会 `ValueError`,
   * 「重新开始标定」会撞 409。而一次标定是分钟级的 —— 没有退出路径 = 卡死。
   */
  it('运行中整行只有一颗「取消标定」', () => {
    status = { ...status, phase: 'flashing_corners', last_valid: true };
    renderScreen();
    const buttons = within(acts()).getAllByRole('button');
    expect(buttons).toHaveLength(1);
    expect(buttons[0]).toHaveTextContent('取消标定');
    fireEvent.click(buttons[0]);
    expect(cancelCalibration).toHaveBeenCalled();
  });

  it('摄像头或 LED 掉线时按不了开始 —— 这条上一版就有,口径没变', () => {
    status = { ...status, capabilities: { camera_ready: false, led_ready: true, geometry_ready: false } };
    renderScreen();
    expect(within(acts()).getByRole('button', { name: '重新开始标定 · 摄像头未连接' })).toBeDisabled();
  });

  /** 标定好了要按两次:第一次是「我真的要作废现在这份」。上一版就有这条。 */
  it('已标定时重来要按两次,第一次只是改文案不发请求', async () => {
    status = { ...status, phase: 'ready', session_calibrated: true, last_valid: true };
    renderScreen();
    fireEvent.click(within(acts()).getByRole('button', { name: '重新标定棋盘' }));
    expect(startCalibration).not.toHaveBeenCalled();
    fireEvent.click(within(acts()).getByRole('button', { name: '已清空，确认重新标定' }));
    await waitFor(() => expect(startCalibration).toHaveBeenCalledWith('manual'));
  });

  it('第一次标定发的是 auto,不是 manual —— 这是既有行为,重画不该顺手改掉', async () => {
    renderScreen();
    fireEvent.click(within(acts()).getByRole('button', { name: '重新开始标定' }));
    await waitFor(() => expect(startCalibration).toHaveBeenCalledWith('auto'));
  });

  // ── 摄像头画面底下那条 ─────────────────────────────────────────────────────

  it('画面底下那条两个数都算得出来,不估', () => {
    status = {
      ...status, phase: 'flashing_corners',
      detected_anchors: Array.from({ length: 3 }, (_, i) => ({ row: i, col: i, x: 0, y: 0, color: 'green' })),
    };
    renderScreen();
    const cap = screen.getByTestId('calib-cap');
    expect(cap).toHaveTextContent('已完成 3 个点');
    expect(cap).toHaveTextContent('3 / 5');
  });

  it('开始后等待移手，首灯前显示等待而非标定中', () => {
    status = { ...status, phase: 'waiting_empty' };
    renderScreen();
    expect(screen.getByTestId('calib-preview-banner')).toHaveTextContent('请把手移开棋盘上方');
    expect(steps()[0]).toHaveAttribute('data-state', 'now');
    expect(within(acts()).getAllByRole('button')).toHaveLength(1);
  });

  it('点击开始即走围棋共用的语音播放器提示移手', async () => {
    startCalibration.mockResolvedValue(undefined);
    renderScreen();
    fireEvent.click(within(acts()).getByRole('button', { name: '重新开始标定' }));
    expect(voiceSpeak).toHaveBeenCalledWith('calibration_move_hand');
  });

  it('遮挡暂停保留已完成的点，动作区仍只有取消标定', () => {
    status = {
      ...status, phase: 'obstructed', pause_reason: 'board_occluded',
      detected_anchors: Array.from({ length: 3 }, (_, i) => ({ row: i, col: i, x: 0, y: 0, color: 'green' })),
    };
    renderScreen();
    expect(screen.getByTestId('calib-preview-banner')).toHaveTextContent('检测到遮挡');
    expect(screen.getByTestId('calib-cap')).toHaveTextContent('3 / 5');
    expect(steps()[2]).toHaveTextContent('已暂停');
    expect(within(acts()).getAllByRole('button')).toHaveLength(1);
    expect(voiceSpeak).toHaveBeenCalledWith('calibration_obstructed');
  });

  it('网格未识别只提示 LED 定位，不显示遮挡暂停', () => {
    status = { ...status, phase: 'flashing_corners', grid_warning: 'grid_not_visible' };
    renderScreen();
    expect(screen.getByText('网格暂未识别，将通过 LED 定位棋盘')).toBeInTheDocument();
    expect(screen.getByTestId('calib-preview-banner')).toHaveTextContent('正在标定');
    expect(screen.queryByText('检测到遮挡，标定已暂停')).not.toBeInTheDocument();
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it.each([
    ['frame_overexposed', '画面过亮', '拉上窗帘'],
    ['frame_underexposed', '画面过暗', '打开室内灯'],
  ] as const)('光线暂停 %s 提示具体调整', (reason, title, guidance) => {
    status = { ...status, phase: 'lighting_paused', pause_reason: reason };
    renderScreen();
    const dialog = screen.getByRole('dialog');
    expect(dialog).toHaveTextContent(title);
    expect(dialog).toHaveTextContent(guidance);
    expect(within(dialog).getByRole('button', { name: '调整后重新检测' })).toBeInTheDocument();
    expect(within(acts()).getAllByRole('button')).toHaveLength(1);
    expect(voiceSpeak).toHaveBeenCalledWith(reason === 'frame_overexposed' ? 'calibration_too_bright' : 'calibration_too_dark');
  });

  it('曝光失败且有可靠的过曝诊断时显示光线弹窗并播报', () => {
    status = {
      ...status,
      phase: 'failed',
      error: 'manual exposure lock readback failed',
      metrics: { exposure: { median: 247, clip_frac: 0.48, shadow_frac: 0.02, reason: 'frame_overexposed', confirmed: true } },
    };
    renderScreen();
    expect(screen.getByRole('dialog')).toHaveTextContent('画面过亮');
    expect(voiceSpeak).toHaveBeenCalledWith('lighting_overexposed');
  });

  it('点击光线重检走统一 Context 动作，重检中不能重复点', async () => {
    recheckLighting.mockResolvedValue(undefined);
    status = { ...status, phase: 'lighting_paused', pause_reason: 'frame_overexposed' };
    const rendered = renderScreen();
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: '调整后重新检测' }));
    await waitFor(() => expect(recheckLighting).toHaveBeenCalledTimes(1));
    rendered.unmount();

    status = { ...status, phase: 'lighting_rechecking' };
    renderScreen();
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: '正在检测…' })).toBeDisabled();
  });

  // ── 没有摄像头的盒子 ───────────────────────────────────────────────────────

  /**
   * 🔴 `/status` 404 ⇒ `disabled`。那台机器上 `/geometry/stream` 会 404、`/calibrate` 会 404、
   * 五步一步都不会走 —— **把这些控件摆出来全是假的**。但返回键必须在。
   */
  it('没配摄像头的盒子:整块换成一句实话,不摆一屏按不动的控件', () => {
    status = { ...status, phase: 'disabled' };
    renderScreen();
    expect(screen.getByTestId('calib-disabled')).toHaveTextContent('这台盒子没有配摄像头');
    expect(screen.queryByTestId('calib-steps')).toBeNull();
    expect(screen.queryByTestId('calib-actions')).toBeNull();
    // 返回**必须**还在:L2 无 Dock、顶栏不带返回,没有它这一屏就是死角
    expect(screen.getByRole('button', { name: /设置/ })).toBeInTheDocument();
  });

  // ── 视图切换 ───────────────────────────────────────────────────────────────

  it('两段常驻都能按,顺序照稿子;没标定时切过去那块自己说人话', () => {
    renderScreen();
    const bar = screen.getByTestId('calib-pagebar');
    const segs = within(bar).getAllByRole('radio');
    expect(segs.map((s) => s.textContent)).toEqual(['原始画面', '俯视矫正']);
    fireEvent.click(segs[1]);
    expect(screen.getByText('完成 LED 标定后生成俯视画面')).toBeInTheDocument();
  });

  it('运行中始终显示实时原始画面，不展示已失效的俯视画面', () => {
    status = { ...status, phase: 'flashing_corners', last_valid: true };
    const { container } = renderScreen();
    expect(within(screen.getByTestId('calib-pagebar')).queryByRole('radio')).toBeNull();
    expect(container.querySelector('canvas[aria-label="摄像头原始画面"]'))
      .toHaveAttribute('data-src', '/api/v1/geometry/snapshot?view=raw&scale=3');
    expect(screen.queryByText('标定进行中，俯视画面在完成后重新生成')).toBeNull();
  });

  it('新几何布局暂时读取失败时保留原始预览，重试成功后只使用新版本俯视画面', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, blob: async () => new Blob() }));
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 528, height: 528, close: vi.fn() }));
    const canvas = vi.spyOn(HTMLCanvasElement.prototype, 'getContext')
      .mockReturnValue({ drawImage: vi.fn() } as unknown as CanvasRenderingContext2D);
    const layout = (revision: number) => ({
      revision, phase: 'ready' as const, stale: false,
      frame: { width: 1920, height: 1080 }, out_size: 950,
      corners: [], points: [] as [number, number][][],
    });
    status = { ...status, phase: 'ready', last_valid: true, geometry_revision: 1 };
    vi.mocked(GeometryAPI.layout)
      .mockResolvedValueOnce(layout(1))
      .mockRejectedValueOnce(new Error('geometry request failed 503'))
      .mockResolvedValueOnce(layout(2));
    const { container, rerender } = renderScreen();
    await waitFor(() => expect(container.querySelector('canvas[aria-label="俯视矫正画面"]'))
      .toHaveAttribute('data-src', '/api/v1/geometry/snapshot?view=warped&revision=1&scale=2'));
    await waitFor(() => expect(container.querySelector('canvas[aria-label="俯视矫正画面"]'))
      .toHaveStyle({ display: 'block' }));
    const oldWarpedCanvas = container.querySelector('canvas[aria-label="俯视矫正画面"]');

    status = { ...status, geometry_revision: 2 };
    rerender(screenTree());
    const rawCanvas = container.querySelector('canvas[aria-label="摄像头原始画面"]');
    expect(rawCanvas).not.toBe(oldWarpedCanvas);
    expect(oldWarpedCanvas?.isConnected).toBe(false);
    expect(rawCanvas)
      .toHaveAttribute('data-src', '/api/v1/geometry/snapshot?view=raw&scale=3');
    expect(container.querySelector('canvas[aria-label="俯视矫正画面"]')).toBeNull();
    await waitFor(() => expect(overlayBuilders.get('原始画面棋盘几何叠加层')).toBeDefined());
    expect(overlayBuilders.get('原始画面棋盘几何叠加层')!({ width: 1920, height: 1080 })).toBeNull();
    await waitFor(() => expect(GeometryAPI.layout).toHaveBeenCalledTimes(2));
    expect(container.querySelector('canvas[aria-label="摄像头原始画面"]')).toBeInTheDocument();

    await waitFor(() => expect(container.querySelector('canvas[aria-label="俯视矫正画面"]'))
      .toHaveAttribute('data-src', '/api/v1/geometry/snapshot?view=warped&revision=2&scale=2'),
    { timeout: 2500 });
    expect(GeometryAPI.layout).toHaveBeenCalledTimes(3);
    canvas.mockRestore();
    vi.unstubAllGlobals();
  });

  it('布局响应版本落后时重试，手动选俯视仍等待当前版本', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('snapshot unavailable')));
    const layout = (revision: number) => ({
      revision, phase: 'ready' as const, stale: false,
      frame: { width: 1920, height: 1080 }, out_size: 950,
      corners: [], points: [] as [number, number][][],
    });
    status = { ...status, phase: 'ready', last_valid: true, geometry_revision: 2 };
    vi.mocked(GeometryAPI.layout).mockResolvedValueOnce(layout(1)).mockResolvedValueOnce(layout(2));
    const { container } = renderScreen();
    fireEvent.click(within(screen.getByTestId('calib-pagebar')).getByRole('radio', { name: '俯视矫正' }));
    await act(async () => { await Promise.resolve(); });
    expect(container.querySelector('canvas[aria-label="俯视矫正画面"]')).toBeNull();
    expect(screen.getByText('完成 LED 标定后生成俯视画面')).toBeInTheDocument();

    await waitFor(() => expect(container.querySelector('canvas[aria-label="俯视矫正画面"]'))
      .toHaveAttribute('data-src', '/api/v1/geometry/snapshot?view=warped&revision=2&scale=2'),
    { timeout: 2500 });
    expect(GeometryAPI.layout).toHaveBeenCalledTimes(2);
    vi.unstubAllGlobals();
  });

  it('状态换版本后忽略上一轮迟到的布局响应', async () => {
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('snapshot unavailable')));
    const layout = (revision: number): GeometryLayout => ({
      revision, phase: 'ready', stale: false,
      frame: { width: 1920, height: 1080 }, out_size: 950,
      corners: [], points: [],
    });
    let resolveOld!: (value: GeometryLayout) => void;
    const oldRequest = new Promise<GeometryLayout>((resolve) => { resolveOld = resolve; });
    status = { ...status, phase: 'ready', last_valid: true, geometry_revision: 1 };
    vi.mocked(GeometryAPI.layout).mockReturnValueOnce(oldRequest).mockResolvedValueOnce(layout(2));
    const { container, rerender } = renderScreen();

    status = { ...status, geometry_revision: 2 };
    rerender(screenTree());
    await waitFor(() => expect(container.querySelector('canvas[aria-label="俯视矫正画面"]'))
      .toHaveAttribute('data-src', '/api/v1/geometry/snapshot?view=warped&revision=2&scale=2'));
    await act(async () => { resolveOld(layout(1)); });
    expect(container.querySelector('canvas[aria-label="俯视矫正画面"]'))
      .toHaveAttribute('data-src', '/api/v1/geometry/snapshot?view=warped&revision=2&scale=2');
    vi.unstubAllGlobals();
  });

  // ── 俯视叠加层与 warped-stream 同一个 pad ─────────────────────────────────

  /**
   * 🔴 2026-09-14 盒上实测:warped-stream 是 950 + 2×53 = **1056** 的方图(网格在 [53, 1002]),
   * `/layout` 报 `warped_margin_cells: 1`;屏 26 重写(869aced6)时调用点丢了第 4 个参数,
   * 叠加层按 margin=0 铺满整张图,四角落在木边上、离真网格线最远一整格。
   * **夹具必须 ≠ 默认值 0**,否则丢参数与传参数算出同一个数,这条闸是瞎的。
   */
  it('俯视叠加层按 layout.warped_margin_cells 内缩:A19 落在 (53,53)、T1 落在 (1002,1002)', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, blob: async () => new Blob() }));
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 528, height: 528, close: vi.fn() }));
    const canvas = vi.spyOn(HTMLCanvasElement.prototype, 'getContext')
      .mockReturnValue({ drawImage: vi.fn() } as unknown as CanvasRenderingContext2D);
    overlayBuilders.clear();
    status = { ...status, phase: 'ready', session_calibrated: true, last_valid: true };
    vi.mocked(GeometryAPI.layout).mockResolvedValue({
      revision: 1, phase: 'ready', stale: false, frame: { width: 1920, height: 1080 },
      out_size: 950, warped_margin_cells: 1, corners: [], points: [],
    });
    renderScreen();
    const label = '俯视画面棋盘几何叠加层';
    await waitFor(() => expect(overlayBuilders.get(label)?.({ width: 1056, height: 1056 })).toBeTruthy());
    // 视口取 warped-stream 的真尺寸 ⇒ scale = 1,读数就是后端那张图上的像素
    const model = overlayBuilders.get(label)!({ width: 1056, height: 1056 })!;
    const at = (l: string) => { const c = model.corners.find((k) => k.label === l)!; return [c.x, c.y]; };
    expect(at('A19')).toEqual([53, 53]);
    expect(at('T1')).toEqual([1002, 1002]);
    canvas.mockRestore();
    vi.unstubAllGlobals();
  });
});


describe('shared translator seam', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    status = { phase: 'failed', session_calibrated: false, last_valid: true,
      capabilities: { camera_ready: true, led_ready: true, geometry_ready: false }, error: 'anchor_not_found:3,15' };
    loaded = true;
    vi.mocked(GeometryAPI.layout).mockRejectedValue(new Error('geometry request failed 409'));
  });
  const dictionary = (locale: 'en' | 'ko') => (key: string, fallback?: string) => ({
    'vision:step_empty': locale === 'en' ? 'Wait for a stable board' : '바둑판 안정 대기',
    'vision:diagnostic_anchor_title': locale === 'en' ? 'LED not found at {point}' : '{point} LED를 찾지 못했습니다',
    'vision:help_title': locale === 'en' ? 'Calibration help' : '보정 안내',
    'vision:relocate_no_board': locale === 'en' ? 'Clear the board edges and retry.' : '가장자리의 장애물을 치운 후 다시 시도하세요.',
  }[key] ?? fallback ?? key);

  it('refreshes an open diagnostic and help dialog without restarting calibration or layout requests', () => {
    const tree = render(screenTree(undefined, dictionary('en')));
    expect(steps()[0]).toHaveTextContent('Wait for a stable board');
    expect(screen.getByTestId('geometry-diagnostic-card')).toHaveTextContent('LED not found at Q16');
    fireEvent.click(screen.getByRole('button', { name: 'Calibration help' }));
    const requests = vi.mocked(GeometryAPI.layout).mock.calls.length;
    tree.rerender(screenTree(undefined, dictionary('ko')));
    expect(screen.getByRole('dialog')).toHaveTextContent('보정 안내');
    expect(screen.getByTestId('geometry-diagnostic-card')).toHaveTextContent('Q16 LED를 찾지 못했습니다');
    expect(GeometryAPI.layout).toHaveBeenCalledTimes(requests);
    expect(startCalibration).not.toHaveBeenCalled();
  });

  it('preserves an unknown technical error even when it matches an object prototype property', async () => {
    status = { ...status, phase: 'required', last_valid: false };
    startCalibration.mockRejectedValueOnce(new Error('constructor'));
    render(screenTree(undefined, dictionary('en')));
    fireEvent.click(within(acts()).getByRole('button', { name: '重新开始标定' }));
    await waitFor(() => expect(screen.getByTestId('geometry-diagnostic-card')).toHaveTextContent('constructor'));
  });

  it('keeps relocation failure as a reason and translates the same failure on refresh', async () => {
    relocate.mockRejectedValueOnce(new Error('no_board_detected'));
    const tree = render(screenTree(undefined, dictionary('en')));
    fireEvent.click(screen.getByTestId('calib-relocate'));
    await waitFor(() => expect(screen.getByTestId('geometry-diagnostic-card')).toHaveTextContent('Clear the board edges and retry.'));
    tree.rerender(screenTree(undefined, dictionary('ko')));
    expect(screen.getByTestId('geometry-diagnostic-card')).toHaveTextContent('가장자리의 장애물을 치운 후 다시 시도하세요.');
    expect(relocate).toHaveBeenCalledTimes(1);
  });

  it('exposes a fallback exit to onBack when cancelCalibration rejects on the lighting pause scrim', async () => {
    const onBack = vi.fn();
    status = {
      ...status,
      phase: 'lighting_paused',
      pause_reason: 'frame_overexposed',
    };
    cancelCalibration.mockRejectedValueOnce(new Error('capture service unreachable'));
    render(
      <ThemeProvider theme={kioskTheme}>
        <MemoryRouter>
          <GeometryCalibrationScreen
            backLabel="返回原局"
            onBack={onBack}
            title="棋盘标定"
            sub="先把棋盘清空 · 四角和天元共 5 个定位点"
          />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const dialog = screen.getByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: '取消标定' }));
    expect(await within(dialog).findByRole('alert')).toBeInTheDocument();
    const fallbackBtn = within(dialog).getByRole('button', { name: '返回原局' });
    expect(fallbackBtn).toBeEnabled();
    fireEvent.click(fallbackBtn);
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it('provides an immediate onBack escape on calib-light-scrim without waiting for cancelCalibration', () => {
    const onBack = vi.fn();
    status = {
      ...status,
      phase: 'lighting_paused',
      pause_reason: 'frame_overexposed',
    };
    cancelCalibration.mockImplementation(() => new Promise(() => {}));
    render(
      <ThemeProvider theme={kioskTheme}>
        <MemoryRouter>
          <GeometryCalibrationScreen
            backLabel="返回原局"
            onBack={onBack}
            title="棋盘标定"
            sub="先把棋盘清空 · 四角和天元共 5 个定位点"
          />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const dialog = screen.getByRole('dialog');
    // Immediately available before cancelCalibration is clicked or finishes
    const backBtn = within(dialog).getByRole('button', { name: '返回原局' });
    expect(backBtn).toBeEnabled();
    fireEvent.click(within(dialog).getByRole('button', { name: '取消标定' }));
    expect(backBtn).toBeEnabled();
    fireEvent.click(backBtn);
    expect(onBack).toHaveBeenCalledTimes(1);
  });
});
