import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { BaipuLoadResponse } from '../../api/baipuApi';
import type { GeometryStatus } from '../../api/geometryApi';
import { REPORT_HINT_LED_COLORS } from '../../api/ledApi';
import type { KifuAlbumDetail, VerifiedAnalysisParameters } from '../../types/kifu';
import type { MoveAnalysis } from '../../types/live';
import { GeometryProvider } from '../context/GeometryContext';
import { VisionProvider } from '../context/VisionContext';
import KifuReportDetailPage from './KifuReportDetailPage';

const mocks = vi.hoisted(() => ({
  getAlbum: vi.fn(),
  navigate: vi.fn(),
  board: {} as Record<string, unknown>,
  hintShow: vi.fn().mockResolvedValue({ ok: true }),
  hintDismiss: vi.fn().mockResolvedValue({ ok: true }),
  visionStatus: vi.fn(),
  visionMonitor: vi.fn().mockResolvedValue(undefined),
  visionSetupMode: vi.fn().mockResolvedValue(undefined),
  visionMoveDetection: vi.fn().mockResolvedValue(undefined),
  visionExpectedBoard: vi.fn().mockResolvedValue(undefined),
  visionMonitorStep: vi.fn().mockResolvedValue(undefined),
  visionPause: vi.fn().mockResolvedValue(undefined),
  visionBind: vi.fn().mockResolvedValue(undefined),
  visionUnbind: vi.fn().mockResolvedValue(undefined),
  baipuLoad: vi.fn(),
  ledPoints: vi.fn().mockResolvedValue({ ok: true, connected: true, shown_at: null, errors: [] }),
  ledClear: vi.fn().mockResolvedValue({ ok: true, connected: true, shown_at: null, errors: [] }),
  geometryStatus: vi.fn(),
}));
vi.mock('react-router-dom', async (original) => ({ ...(await original<typeof import('react-router-dom')>()), useNavigate: () => mocks.navigate }));
vi.mock('../../context/AuthContext', () => ({ useAuth: () => ({ isLoading: false, isGuest: false, identityKey: 'kifu-detail-owner', token: 'test-token', isAuthenticated: true }) }));
vi.mock('../../api/kifuApi', () => ({ KifuAPI: { getAlbum: mocks.getAlbum } }));
vi.mock('../../utils/websocketUrl', () => ({ websocketUrl: (path: string) => path }));
vi.mock('../../api', async (original) => {
  const actual = await original<typeof import('../../api')>();
  return {
    ...actual,
    API: {
      ...actual.API,
      hintShow: (...args: unknown[]) => mocks.hintShow(...args),
      hintDismiss: (...args: unknown[]) => mocks.hintDismiss(...args),
      visionStatus: (...args: unknown[]) => mocks.visionStatus(...args),
      visionMonitor: (...args: unknown[]) => mocks.visionMonitor(...args),
      visionSetupMode: (...args: unknown[]) => mocks.visionSetupMode(...args),
      visionMoveDetection: (...args: unknown[]) => mocks.visionMoveDetection(...args),
      visionExpectedBoard: (...args: unknown[]) => mocks.visionExpectedBoard(...args),
      visionMonitorStep: (...args: unknown[]) => mocks.visionMonitorStep(...args),
      visionPause: (...args: unknown[]) => mocks.visionPause(...args),
      visionBind: (...args: unknown[]) => mocks.visionBind(...args),
      visionUnbind: (...args: unknown[]) => mocks.visionUnbind(...args),
    },
  };
});
vi.mock('../../api/baipuApi', async (original) => {
  const actual = await original<typeof import('../../api/baipuApi')>();
  return {
    ...actual,
    BaipuAPI: {
      ...actual.BaipuAPI,
      load: (...args: unknown[]) => mocks.baipuLoad(...args),
    },
  };
});
vi.mock('../../api/ledApi', async (original) => {
  const actual = await original<typeof import('../../api/ledApi')>();
  return {
    ...actual,
    LedAPI: {
      ...actual.LedAPI,
      points: (...args: unknown[]) => mocks.ledPoints(...args),
      clear: (...args: unknown[]) => mocks.ledClear(...args),
    },
  };
});
vi.mock('../../api/geometryApi', async (original) => {
  const actual = await original<typeof import('../../api/geometryApi')>();
  return {
    ...actual,
    GeometryAPI: {
      ...actual.GeometryAPI,
      status: (...args: unknown[]) => mocks.geometryStatus(...args),
    },
  };
});
const candidate = { move: 'Q10', visits: 800, winrate: 0.64, score_lead: 4.1, prior: 0.5, pv: ['Q10', 'D10'], psv: 1 };
const analysis: MoveAnalysis = {
  match_id: '7', move_number: 0, move: null, player: null, winrate: 0.6, score_lead: 3,
  top_moves: Array.from({ length: 10 }, (_, i) => ({ ...candidate, move: `A${i + 1}` })), ownership: null,
  is_brilliant: false, is_mistake: false, is_questionable: false, delta_score: 0, delta_winrate: 0,
};
let analysisByMove: Record<number, MoveAnalysis> = { 0: analysis };
let analysisFailed = false;
let analysisParameters: VerifiedAnalysisParameters | null = null;
let parametersValid: boolean | undefined;
let analysisCompleted = false;
vi.mock('../../features/kifu/useKifuAnalysis', () => ({ useKifuAnalysis: () => ({
  detail: { status: analysisCompleted ? 'completed' : 'running', analyzed_moves: 0, total_moves: 2, requested_visits: 1500, moves: analysisCompleted ? [analysis] : [],
    analysis_parameters: analysisParameters, parameters_valid: parametersValid, parameters_verified: analysisParameters?.verified === true },
  analysisByMove, error: analysisFailed,
}) }));
vi.mock('../../components/live/LiveBoard', () => ({ default: (props: Record<string, unknown>) => {
  mocks.board = props;
  return <button onClick={() => (props.onTryMove as (move: string) => void)?.('D4')}>place try</button>;
} }));
const album: KifuAlbumDetail = {
  id: 7, player_black: '黑棋手', player_white: '白棋手', black_rank: '9p', white_rank: '8p',
  event: '赛事甲', round_name: '决赛', result: 'W+R', date_played: '2026-10-01', rules: 'japanese',
  komi: 6.5, handicap: 2, board_size: 19, move_count: 2, place: '上海', source: 'archive',
  sources: ['archive', 'source-b'], sgf_content: '(;SZ[19]HA[2]AB[dd][pp];W[dp];B[pd])',
};
function renderPage() {
  return render(<MemoryRouter initialEntries={['/kiosk/kifu/7']}><Routes>
    <Route path="/kiosk/kifu/:kifuId" element={<KifuReportDetailPage />} />
  </Routes></MemoryRouter>);
}
async function loaded() { await screen.findByTestId('kifu-report-ai'); }
function pickTab(name: string) {
  fireEvent.click(screen.getByRole('button', { name, exact: true }));
}

describe('职业报告固定右栏', () => {
  beforeEach(() => { vi.clearAllMocks(); mocks.getAlbum.mockResolvedValue(album); analysisByMove = { 0: analysis }; analysisFailed = false; analysisParameters = null; parametersValid = undefined; analysisCompleted = false; });

  it('让子局按SGF白方视角显示前七和第八行实战，PSV分母包含全部十条候选', async () => {
    renderPage(); await loaded();
    const rows = screen.getAllByTestId('ai-recommend-row');
    expect(rows).toHaveLength(8);
    expect(rows[6]).toHaveTextContent('A7');
    expect(rows[7]).toHaveTextContent('D4实战');
    expect(rows[0]).toHaveTextContent('10%');
    expect(rows[0]).toHaveTextContent('−4.1');
    expect(rows[0]).toHaveTextContent('36.0%');
    expect(mocks.board.currentMove).toBe(2);
    expect(screen.getByTestId('kifu-report-head')).toHaveTextContent('1500 visits');
    expect(screen.getByTestId('kifu-report-head')).toHaveTextContent('分析中');
  });

  it('当前局面无分析时显示真实状态，不创建候选占位，详情不重复状态', async () => {
    analysisByMove = {};
    renderPage(); await loaded();
    expect(screen.queryAllByTestId('ai-recommend-row')).toHaveLength(0);
    expect(screen.queryAllByTestId('ai-recommend-empty-row')).toHaveLength(0);
    expect(within(screen.getByTestId('kifu-report-ai')).getByText('当前局面暂无分析数据')).toBeVisible();
    expect(screen.getByTestId('kifu-report-head')).toHaveTextContent('分析中');
    expect(screen.getByTestId('kifu-report-scores')).toHaveTextContent('—');
    expect(screen.getByTestId('kifu-report-scores')).not.toHaveTextContent('0.0%');
    expect(screen.getByRole('button', { name: '领地' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '对局详情' }));
    expect(screen.getAllByTestId('kifu-report-head')).toHaveLength(1);
    expect(within(screen.getByRole('dialog', { name: '对局详情' })).getByTestId('kifu-report-head')).toHaveTextContent('分析中');
    fireEvent.click(screen.getByRole('button', { name: '关闭' }));
    expect(screen.getByTestId('kifu-report-head')).toHaveTextContent('分析中');
  });

  it('候选变化可预览及清空，试下可落子和清空，翻手清掉试下', async () => {
    renderPage(); await loaded();
    fireEvent.click(screen.getAllByTestId('ai-recommend-row')[0]);
    expect(mocks.board.pvMoves).toEqual(['Q10', 'D10']);
    fireEvent.click(screen.getByRole('button', { name: '清除变化' }));
    expect(mocks.board.pvMoves).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    fireEvent.click(screen.getByRole('button', { name: 'place try' }));
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    expect(mocks.board.tryMoves).toBeUndefined();
    fireEvent.click(screen.getByRole('button', { name: '试下' }));
    fireEvent.click(screen.getByRole('button', { name: 'place try' }));
    fireEvent.click(screen.getByRole('button', { name: '下一手' }));
    expect(mocks.board.tryMoves).toEqual([]);
    expect(mocks.board.currentMove).toBe(3);
  });

  it('坐标切换保留四条刻度带及棋盘几何参数', async () => {
    renderPage(); await loaded();
    fireEvent.click(screen.getByRole('button', { name: '坐标' }));
    expect(screen.getByTestId('kifu-report-detail-board')).toHaveAttribute('data-coordinates', 'false');
    expect(document.querySelectorAll('.kiosk-board__ruler')).toHaveLength(4);
    expect(mocks.board.showCoordinates).toBe(false);
  });

  it('六页签内联显示，放大和收起保留图表页签、阶段及棋手筛选', async () => {
    renderPage(); await loaded();
    expect(screen.queryByRole('dialog')).toBeNull();
    const tabs = within(screen.getByRole('group', { name: '着手评价' }));
    for (const name of ['推荐', '走势', '妙手', '失误', '发挥水准', 'AI吻合度']) {
      expect(tabs.getByRole('button', { name, exact: true })).toHaveAttribute('aria-pressed', String(name === '推荐'));
    }
    expect(screen.queryByRole('button', { name: '分析', exact: true })).toBeNull();
    pickTab('妙手');
    fireEvent.click(screen.getByRole('button', { name: '布局', exact: true }));
    fireEvent.click(screen.getByRole('button', { name: '白方', exact: true }));
    const panel = screen.getByTestId('grade-panel');
    fireEvent.click(screen.getByRole('button', { name: '放大当前分析图表或推荐列表' }));
    const dialog = screen.getByRole('dialog', { name: '妙手', exact: true });
    expect(within(dialog).getByTestId('grade-panel')).toBe(panel);
    expect(screen.getAllByTestId('grade-panel')).toHaveLength(1);
    for (const name of ['妙手', '布局', '白方']) {
      expect(within(dialog).getByRole('button', { name, exact: true })).toHaveAttribute('aria-pressed', 'true');
    }
    fireEvent.click(within(dialog).getByRole('button', { name: '收起分析工作区' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByTestId('grade-panel')).toBe(panel);
    for (const name of ['妙手', '布局', '白方']) {
      expect(screen.getByRole('button', { name, exact: true })).toHaveAttribute('aria-pressed', 'true');
    }
    pickTab('推荐');
    expect(screen.getAllByTestId('ai-recommend-row')).toHaveLength(8);
  });

  it('详情保留赛事日期结果段位规则贴目状态来源，查看棋谱仍跳转原页', async () => {
    renderPage(); await loaded();
    fireEvent.click(screen.getByRole('button', { name: '对局详情' }));
    const dialog = screen.getByRole('dialog', { name: '对局详情' });
    for (const value of ['赛事甲', '2026-10-01', 'W+R', '九段', '八段', 'japanese', '6.5', '分析中', 'archive', 'source-b']) expect(dialog).toHaveTextContent(value);
    expect(dialog).not.toHaveTextContent('已核验');
    fireEvent.click(screen.getByRole('button', { name: '查看棋谱' }));
    expect(mocks.navigate).toHaveBeenCalledWith('/kiosk/kifu/7/replay');
  });

  it('详情共用棋谱段位展示，保留规范化裸段的系统未知含义', async () => {
    mocks.getAlbum.mockResolvedValue({ ...album, black_rank: '7d', white_rank: '7d', display_black_rank: '7p', display_white_rank: '7段' });
    renderPage(); await loaded();
    fireEvent.click(screen.getByRole('button', { name: '对局详情' }));
    const dialog = screen.getByRole('dialog', { name: '对局详情' });
    expect(dialog).toHaveTextContent('黑棋手 · 七段');
    expect(dialog).toHaveTextContent('白棋手 · 七段');
    expect(dialog).not.toHaveTextContent('业余');
  });

  it('读取棋谱失败提供重试，分析读取失败也提供重试', async () => {
    mocks.getAlbum.mockRejectedValueOnce(new Error('offline'));
    analysisFailed = true;
    renderPage();
    await screen.findByText('职业棋局暂时无法读取');
    fireEvent.click(screen.getByRole('button', { name: '重试加载' }));
    await loaded();
    await waitFor(() => expect(mocks.getAlbum).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId('kifu-report-detail-shell').querySelector('.report-analysis-rail__notices [role="status"]')).toHaveTextContent('分析状态暂时无法读取');
    expect(screen.getByTestId('kifu-report-detail-shell').querySelector('.report-playback button[aria-label="播放"]')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '重试加载' }));
    expect(mocks.navigate).toHaveBeenCalledWith(0);
  });

  it('version 2 已审纠正参数覆盖原始规则，详情分别保留 SGF 值和零贴目', async () => {
    analysisParameters = { version: 2, verified: true, rules: 'japanese', komi: 0,
      sgf_sha256: 'sgf', parameter_sha256: 'parameters', provenance: {} };
    mocks.getAlbum.mockResolvedValue({ ...album, rules: 'chinese' });
    renderPage(); await loaded();
    expect(screen.queryByRole('button', { name: '查看棋谱' })).toBeNull();
    const actions = within(screen.getByTestId('kifu-report-actions')).getAllByRole('button');
    expect(actions).toHaveLength(4);
    ['试下', '领地', '支招', '实体盘'].forEach((name, index) => expect(actions[index]).toHaveAccessibleName(name));
    const toggles = within(screen.getByTestId('kifu-report-toggles')).getAllByRole('button');
    expect(toggles).toHaveLength(2);
    ['手数', '坐标'].forEach((name, index) => expect(toggles[index]).toHaveAccessibleName(name));
    expect(screen.getByRole('button', { name: '领地' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: '对局详情' }));
    const dialog = screen.getByRole('dialog', { name: '对局详情' });
    const metadata = screen.getByTestId('kifu-report-metadata');
    expect(metadata.querySelectorAll('span')).toHaveLength(3);
    expect(within(metadata).getByText('日本规则', { exact: true })).toBeInTheDocument();
    expect(within(metadata).getByText('贴目 0', { exact: true })).toBeInTheDocument();
    expect(dialog).toHaveTextContent('日本规则');
    expect(within(dialog).getByText('SGF 规则').parentElement).toHaveTextContent('chinese');
    expect(within(dialog).getByText('SGF 贴目').parentElement).toHaveTextContent('6.5');
    expect(within(dialog).getByText('贴目').parentElement).toHaveTextContent('0');
  });

  it.each([['japanese', 6.5, '日本规则'], ['chinese', 7.5, '中国规则']] as const)('valid default %s reports show completion and explain the source in details', async (rules, komi, label) => {
    analysisParameters = { version: 3, verified: false, rules, komi,
      sgf_sha256: 'sgf', parameter_sha256: 'parameters',
      provenance: { source: 'komi_default', raw_rules: null, raw_komi: String(komi), policy: 'komi-default-v1' } };
    parametersValid = true;
    analysisCompleted = true;
    mocks.getAlbum.mockResolvedValue({ ...album, rules: 'japanese', komi });
    renderPage(); await loaded();
    expect(screen.queryByTestId('kifu-report-head')).toBeNull();
    expect(screen.getAllByTestId('ai-recommend-row')).toHaveLength(8);
    fireEvent.click(screen.getByRole('button', { name: '对局详情' }));
    const dialog = screen.getByRole('dialog', { name: '对局详情' });
    const metadata = screen.getByTestId('kifu-report-metadata');
    expect(metadata.querySelectorAll('span')).toHaveLength(3);
    expect(within(metadata).getByText(label, { exact: true })).toBeInTheDocument();
    expect(within(metadata).getByText(`贴目 ${komi}`, { exact: true })).toBeInTheDocument();
    expect(dialog).toHaveTextContent('分析已完成');
    expect(within(dialog).getByText('SGF 规则').parentElement).toHaveTextContent('—');
    expect(within(dialog).getByText('SGF 贴目').parentElement).toHaveTextContent(String(komi));
    expect(within(dialog).getByText('分析规则', { exact: true }).parentElement).toHaveTextContent(`${label}`);
    expect(within(dialog).getByText('贴目', { exact: true }).parentElement).toHaveTextContent(String(komi));
    expect(within(dialog).getByText('规则来源').parentElement).toHaveTextContent(`SGF 未记录规则；按贴目 ${komi} 默认采用${label}，未核验赛事实际规则。`);
    expect(dialog).not.toHaveTextContent('已核验');
  });
});


describe('职业报告内联实体盘', () => {
  class FakeSocket {
    static instances: FakeSocket[] = [];
    onopen: (() => void) | null = null;
    onclose: (() => void) | null = null;
    onmessage: ((event: { data: string }) => void) | null = null;
    onerror: ((err: unknown) => void) | null = null;
    close = vi.fn();
    constructor() { FakeSocket.instances.push(this); }
  }

  function renderWithHardware() {
    return render(
      <MemoryRouter initialEntries={['/kiosk/kifu/7']}>
        <VisionProvider>
          <GeometryProvider>
            <Routes>
              <Route path="/kiosk/kifu/:kifuId" element={<KifuReportDetailPage />} />
            </Routes>
          </GeometryProvider>
        </VisionProvider>
      </MemoryRouter>,
    );
  }

  beforeEach(() => {
    vi.clearAllMocks();
    FakeSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeSocket);
    mocks.getAlbum.mockResolvedValue(album);
    analysisByMove = { 0: analysis };
    analysisFailed = false;
    analysisParameters = null;
    parametersValid = undefined;
    analysisCompleted = true;
    mocks.hintShow.mockClear();
    mocks.hintDismiss.mockClear();
    mocks.ledPoints.mockClear().mockResolvedValue({ ok: true, connected: true, shown_at: null, errors: [] });
    mocks.ledClear.mockClear().mockResolvedValue({ ok: true, connected: true, shown_at: null, errors: [] });
    mocks.visionMonitor.mockClear().mockResolvedValue(undefined);
    mocks.visionSetupMode.mockClear().mockResolvedValue(undefined);
    mocks.visionMoveDetection.mockClear().mockResolvedValue(undefined);
    mocks.visionExpectedBoard.mockClear().mockResolvedValue(undefined);
    mocks.visionMonitorStep.mockClear().mockResolvedValue(undefined);
    mocks.visionPause.mockClear().mockResolvedValue(undefined);
    mocks.visionStatus.mockResolvedValue({
      enabled: true,
      camera_connected: true,
      pose_locked: true,
      sync_state: 'idle',
      bound_session_id: null,
      recognition_ready: true,
      led_connected: true,
    });
    mocks.geometryStatus.mockResolvedValue({
      phase: 'ready',
      session_calibrated: true,
      last_valid: true,
      capabilities: { camera_ready: true, led_ready: true, geometry_ready: true },
    } satisfies GeometryStatus);
    mocks.baipuLoad.mockResolvedValue({
      board_size: 19,
      total_steps: 4,
      steps: [
        { kind: 'setup', move_index: 0, property: 'AB', row: 15, col: 3, color: 'B', removed: [], board_hash: 's1' },
        { kind: 'setup', move_index: 0, property: 'AB', row: 3, col: 15, color: 'B', removed: [], board_hash: 's2' },
        { kind: 'move', move_index: 0, property: 'W', row: 15, col: 3, color: 'W', removed: [], board_hash: 'm1' },
        { kind: 'move', move_index: 1, property: 'B', row: 3, col: 15, color: 'B', removed: [], board_hash: 'm2' },
      ],
    } satisfies BaipuLoadResponse);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('实体盘关闭时切换支招仅在电子盘生效，绝不触发硬件提示或LED', async () => {
    renderPage(); await loaded();
    expect(mocks.board.showAiMarkers).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    expect(mocks.board.showAiMarkers).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    expect(mocks.board.showAiMarkers).toBe(true);
    expect(mocks.hintShow).not.toHaveBeenCalled();
    expect(mocks.hintDismiss).not.toHaveBeenCalled();
    expect(mocks.ledPoints).not.toHaveBeenCalled();
    expect(mocks.ledClear).not.toHaveBeenCalled();
    expect(FakeSocket.instances).toHaveLength(0);
  });

  it('点击实体盘留在报告页、重置默认支招并回到第0手、禁用播放', async () => {
    analysisByMove = { 0: analysis, 2: { ...analysis, move_number: 2 } };
    renderPage(); await loaded();
    expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('2/2 手');
    expect(mocks.board.showAiMarkers).toBe(true);
    expect(screen.getByLabelText('播放')).toBeEnabled();

    const physicalBtn = screen.getByRole('button', { name: '实体盘' });
    fireEvent.click(physicalBtn);
    await waitFor(() => expect(mocks.baipuLoad).toHaveBeenCalledWith({ sgf: album.sgf_content }));
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(physicalBtn).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByRole('button', { name: '支招' })).toHaveAttribute('aria-pressed', 'false');
    expect(mocks.board.showAiMarkers).toBe(false);
    expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('0/2 手');
    expect(screen.getByLabelText('播放')).toBeDisabled();
  });

  it('非19路报告不能进入实体盘摆谱', async () => {
    mocks.getAlbum.mockResolvedValue({ ...album, board_size: 9, sgf_content: '(;SZ[9];B[dd])' });
    renderPage(); await loaded();
    expect(screen.getByRole('button', { name: '实体盘' })).toBeDisabled();
  });

  it('串联真实物理摆谱、推进游标、支招稳态彩虹灯与关闭清灯', async () => {
    const move1Analysis: MoveAnalysis = {
      ...analysis,
      move_number: 1,
      top_moves: [
        { ...candidate, move: 'Q10' },
        { ...candidate, move: 'D10', visits: 400 },
      ],
    };
    analysisByMove = { 0: analysis, 1: move1Analysis, 2: { ...analysis, move_number: 2 } };

    renderWithHardware();
    await loaded();
    await waitFor(() => expect(mocks.geometryStatus).toHaveBeenCalled());
    await waitFor(() => expect(mocks.visionStatus).toHaveBeenCalled());

    fireEvent.click(screen.getByRole('button', { name: '实体盘' }));
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(mocks.board.showAiMarkers).toBe(false);
    expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('0/2 手');
    expect(screen.getByLabelText('播放')).toBeDisabled();

    await waitFor(() => expect(mocks.baipuLoad).toHaveBeenCalledWith({ sgf: album.sgf_content }));
    await waitFor(() => expect(FakeSocket.instances).toHaveLength(1));
    act(() => { FakeSocket.instances[0].onopen?.(); });
    await waitFor(() => expect(mocks.visionSetupMode).toHaveBeenCalledTimes(1));

    const setupId0 = mocks.visionSetupMode.mock.calls[0][1] as string;
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: { setup_id: setupId0 } }) });
    });
    await waitFor(() => expect(mocks.ledPoints).toHaveBeenLastCalledWith([
      { row: 15, col: 3, color: 'white' },
    ]));

    // Confirm move 1 -> cursor advances 0 -> 1
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 15, col: 3, color: 2 } }) });
    });
    await waitFor(() => expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('1/2 手'));
    await waitFor(() => expect(mocks.ledPoints).toHaveBeenLastCalledWith([
      { row: 3, col: 15, color: 'black' },
    ]));

    // Open 支招 at move 1 -> pauses recognition and lights steady rainbow LEDs
    mocks.visionMoveDetection.mockClear();
    mocks.visionPause.mockClear();
    mocks.ledPoints.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    await waitFor(() => expect(mocks.visionMoveDetection).toHaveBeenCalledWith(false));
    await waitFor(() => expect(mocks.visionPause).toHaveBeenCalledWith(true));
    await waitFor(() => expect(mocks.ledPoints).toHaveBeenCalledWith([
      { row: 9, col: 15, color: REPORT_HINT_LED_COLORS[0] },
      { row: 9, col: 3, color: REPORT_HINT_LED_COLORS[1] },
    ]));
    expect(screen.queryByTestId('report-physical-notice')).toBeNull();

    // Close 支招 -> resumes recognition and re-lights step 2 guide LED
    mocks.visionSetupMode.mockClear();
    mocks.visionPause.mockClear();
    mocks.ledPoints.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '支招' }));
    await waitFor(() => expect(mocks.visionSetupMode).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(mocks.visionPause).toHaveBeenCalledWith(false));
    const restoreSetupId = mocks.visionSetupMode.mock.calls[0][1] as string;
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: { setup_id: restoreSetupId } }) });
    });
    await waitFor(() => expect(mocks.ledPoints).toHaveBeenLastCalledWith([
      { row: 3, col: 15, color: 'black' },
    ]));

    // Confirm move 2 -> cursor advances 1 -> 2
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 3, col: 15, color: 1 } }) });
    });
    await waitFor(() => expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('2/2 手'));

    // Close 实体盘 -> clears LEDs and stays on report page
    mocks.ledClear.mockClear();
    fireEvent.click(screen.getByRole('button', { name: '实体盘' }));
    expect(screen.getByRole('button', { name: '实体盘' })).toHaveAttribute('aria-pressed', 'false');
    await waitFor(() => expect(mocks.ledClear).toHaveBeenCalled());
    expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('2/2 手');
    expect(mocks.navigate).not.toHaveBeenCalled();
  });

  it('实体盘落子确认同步落声且不重复播放，手动前后翻手仍正常响', async () => {
    const soundEngine = await import('../../utils/soundEngine');
    const soundOrder: string[] = [];
    const playSpy = vi.spyOn(soundEngine, 'playSoundUrl').mockImplementation(() => {
      soundOrder.push(`sound@board:${String(mocks.board.currentMove)}`);
      return null;
    });

    renderWithHardware();
    await loaded();
    await waitFor(() => expect(mocks.geometryStatus).toHaveBeenCalled());
    await waitFor(() => expect(mocks.visionStatus).toHaveBeenCalled());

    playSpy.mockClear();
    soundOrder.length = 0;
    fireEvent.click(screen.getByRole('button', { name: '实体盘' }));
    await waitFor(() => expect(mocks.baipuLoad).toHaveBeenCalledWith({ sgf: album.sgf_content }));
    await waitFor(() => expect(FakeSocket.instances).toHaveLength(1));
    act(() => { FakeSocket.instances[0].onopen?.(); });
    await waitFor(() => expect(mocks.visionSetupMode).toHaveBeenCalledTimes(1));

    const setupId0 = mocks.visionSetupMode.mock.calls[0][1] as string;
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'setup_complete', data: { setup_id: setupId0 } }) });
    });
    expect(playSpy).not.toHaveBeenCalled();

    // Confirm move 1 (W D4): sound fires BEFORE board re-renders with move 1 (2 setup + 1 = cursor 3) and does NOT double-play.
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 15, col: 3, color: 2 } }) });
    });
    await waitFor(() => expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('1/2 手'));
    expect(playSpy).toHaveBeenCalledTimes(1);
    expect(soundOrder[0]).toBe('sound@board:2');

    // Confirm move 2 (B Q16): sound fires BEFORE board re-renders with move 2 (cursor 4) and does NOT double-play.
    act(() => {
      FakeSocket.instances[0].onmessage?.({ data: JSON.stringify({ type: 'move_confirmed', data: { row: 3, col: 15, color: 1 } }) });
    });
    await waitFor(() => expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('2/2 手'));
    expect(playSpy).toHaveBeenCalledTimes(2);
    expect(soundOrder[1]).toBe('sound@board:3');

    // Manual backward click plays post-render via useReplayStoneSound.
    fireEvent.click(screen.getByRole('button', { name: '上一手' }));
    await waitFor(() => expect(screen.getByTestId('kifu-report-movenav')).toHaveTextContent('1/2 手'));
    expect(playSpy).toHaveBeenCalledTimes(3);
    expect(soundOrder[2]).toBe('sound@board:3');

    playSpy.mockRestore();
  });
});
