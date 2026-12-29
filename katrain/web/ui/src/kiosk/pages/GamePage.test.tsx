import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor, act, within } from '@testing-library/react';
import { MemoryRouter, Routes, Route, useNavigate } from 'react-router-dom';
import { ThemeProvider } from '@mui/material';
import { kioskTheme } from '../theme';
import { API, ApiError, type GameState, type PhysicalEngineErrorState } from '../../api';
import { i18n } from '../../i18n';
import GamePage, { deriveAiTurnState } from './GamePage';
import { getCurrentKioskActivityStorage, __resetKioskActivityStorageForTests } from '../storage/kioskActivityStorage';

// --- Mocks -----------------------------------------------------------------

const { mockPlaySound } = vi.hoisted(() => ({ mockPlaySound: vi.fn() }));
vi.mock('../../hooks/useSound', () => ({ useSound: () => ({ play: mockPlaySound, stop: vi.fn() }) }));

vi.mock('../../context/AuthContext', () => ({
  useAuth: () => ({ token: 'mock-token', isAuthenticated: true, user: { id: 1, username: 'test' }, login: vi.fn(), logout: vi.fn() }),
}));

interface MockBoardProps {
  engineOverlay?: unknown;
  analysisToggles?: Record<string, boolean>;
  playerColor?: 'B' | 'W' | null;
  onPaintedNode?: (nodeId: number) => void;
  onMove?: (x: number, y: number) => void;
}
const { capturedBoardProps } = vi.hoisted(() => ({
  capturedBoardProps: { current: null as MockBoardProps | null },
}));
vi.mock('../../components/Board', () => ({
  default: (props: MockBoardProps) => { capturedBoardProps.current = props; return <div data-testid="board">Board</div>; },
}));

// Exposes onAction so state-D (resign) tests can drive the real GamePage resign flow
// without a full GameControlPanel render. `onTimeExpired` is captured (S3-5: real edge-trigger
// logic lives in GameControlPanel itself, already covered by GameControlPanel.clock.test.tsx —
// here we only need to prove GamePage wires/omits the prop and reacts to it correctly) AND
// exposed via a button so tests can fire it like GameControlPanel's real edge-trigger effect would.
interface MockControlPanelProps {
  onAction: (action: string) => void;
  onTimeExpired?: () => void;
  onTimeout?: (color: 'B' | 'W') => void;
  statusSlot?: React.ReactNode;
  physicalStatus?: string | null;
}
const { capturedControlPanelProps } = vi.hoisted(() => ({
  capturedControlPanelProps: { current: null as MockControlPanelProps | null },
}));
vi.mock('../components/game/GameControlPanel', () => ({
  default: (props: MockControlPanelProps) => {
    capturedControlPanelProps.current = props;
    return (
      <div data-testid="game-control-panel">
        {/* F4: 状态条现在由 GamePage 经 statusSlot 传入、GameControlPanel 渲染 —— mock 照实转发,
            否则「auto-count-status」相关断言对 GamePage 完全不渲染它这个回归免疫。 */}
        {props.statusSlot}
        <i className="ghint">{props.physicalStatus}</i>
        <button onClick={() => props.onAction('resign')}>MOCK_RESIGN</button>
        <button onClick={() => props.onAction('count')}>MOCK_COUNT</button>
        <button onClick={() => props.onAction('ogs-score-accept')}>MOCK_OGS_ACCEPT</button>
        <button onClick={() => props.onAction('ogs-score-reject')}>MOCK_OGS_REJECT</button>
        <button onClick={() => props.onTimeExpired?.()}>MOCK_TIMEOUT</button>
      </div>
    );
  },
}));

const { writeActiveSession, clearActiveSession, readActiveSession } = vi.hoisted(() => ({
  writeActiveSession: vi.fn(),
  clearActiveSession: vi.fn(),
  readActiveSession: vi.fn(),
}));
// `readSessionPlayOnBoard`(泳道 B)从活动会话读开局那一刻定下的 onBoard;这里桩成「没有活动会话」,
// 走回落到偏好的那一支 —— 即合并前本文件各用例依赖的行为。
vi.mock('../utils/activeSession', () => ({ writeActiveSession, clearActiveSession, readActiveSession }));

const { mockCalibrate, mockRelocate, mockGeometryRefresh, geometryState } = vi.hoisted(() => ({ mockCalibrate: vi.fn().mockResolvedValue({}), mockRelocate: vi.fn().mockResolvedValue(undefined), mockGeometryRefresh: vi.fn(), geometryState: { phase: 'ready', revision: 3, loaded: true, recognitionReady: true } }));
vi.mock('../context/GeometryContext', () => ({ useOptionalGeometry: () => ({
  startCalibration: mockCalibrate, completeRecalibration: vi.fn(), loaded: geometryState.loaded, refresh: mockGeometryRefresh, relocate: mockRelocate,
  status: { phase: geometryState.phase, session_calibrated: geometryState.phase === 'ready', geometry_revision: geometryState.revision, capabilities: { geometry_ready: geometryState.phase === 'ready', recognition_ready: geometryState.recognitionReady, model_ready: true } },
}) }));
vi.mock('../components/vision/GeometryCalibrationScreen', () => ({ default: ({ onBack }: { onBack: () => void }) => <div data-testid="calib-screen"><button onClick={onBack}>返回原局</button></div> }));
const { mockLadderStatus } = vi.hoisted(() => ({ mockLadderStatus: vi.fn() }));
vi.mock('../../features/aiLadder/api', () => ({ getAiLadderStatus: mockLadderStatus }));
const { strictBox } = vi.hoisted(() => ({ strictBox: { value: false } }));
vi.mock('../shell/boxUrls', () => ({ get isStrictBoxKiosk() { return strictBox.value; } }));

let mockIsVisionEnabled = false;
let mockVisionLoaded = true;
let mockPoseLocked = true;
let mockCameraConnected = true;
let mockRecognitionReady = true;
const mockRefreshStatus = vi.fn();
const currentVisionStatus = () => ({ enabled: mockIsVisionEnabled, cameraConnected: mockCameraConnected, poseLocked: mockPoseLocked, syncState: 'idle', boundSessionId: 'test-session', recognitionReady: mockRecognitionReady, ledConnected: null });
vi.mock('../context/VisionContext', () => ({
  useVision: () => ({
    visionStatus: currentVisionStatus(),
    isVisionEnabled: mockIsVisionEnabled, loaded: mockVisionLoaded,
    refreshStatus: mockRefreshStatus,
  }),
}));

let mockLatestEvent: { type: string; data: Record<string, unknown> } | null = null;
let mockBindState: 'preparing' | 'ready' | 'error' = 'ready';
const mockRetryBind = vi.fn();
let mockSyncEvents: { seq: number; type: string; data: Record<string, unknown> }[] = [];
vi.mock('../hooks/useVisionSync', () => ({
  useVisionSync: () => ({ syncEvents: mockSyncEvents, latestEvent: mockLatestEvent, setupProgress: null, isSetupComplete: false, bindState: mockBindState, retryBind: mockRetryBind }),
}));

const mockSetSessionId = vi.fn();
const mockHandleAction = vi.fn();
const mockOnMove = vi.fn().mockResolvedValue(undefined);
const mockOnNavigate = vi.fn();
const mockSetGameState = vi.fn();
const mockRefreshStateForRecovery = vi.fn().mockResolvedValue('applied');
const mockReconnect = vi.fn();
const { mockAcknowledgePaintedNode, capturedSessionOptions } = vi.hoisted(() => ({
  mockAcknowledgePaintedNode: vi.fn(),
  capturedSessionOptions: { current: null as { deferMoveSoundUntilPaint?: boolean; centralRoom?: boolean;
    onCountRequest?: (data: { requester_id: number; requester_name: string }) => void;
    onCountRejected?: () => void; onCountTimeout?: () => void } | null },
}));

let mockGameState: GameState | undefined;
let mockConnectionLost: 'central' | 'dropped' | 'gone' | 'rejected' | null = null;
let mockSessionError: string | null = null;
let mockGameEndData: { reason: 'forfeit'; result: string } | null = null;
let mockPhysicalReminder: { kind: 'reminder' | 'escalation'; to_place: number[][]; to_remove: number[][] } | null = null;
let mockPhysicalEngineError: PhysicalEngineErrorState | null = null;

vi.mock('../../hooks/useGameSession', () => ({
  useGameSession: (options: NonNullable<typeof capturedSessionOptions.current>) => {
    capturedSessionOptions.current = options;
    return {
      sessionId: 'test-session',
      setSessionId: mockSetSessionId,
      gameState: mockGameState,
      setGameState: mockSetGameState,
      refreshStateForRecovery: mockRefreshStateForRecovery,
      error: mockSessionError,
      connectionLost: mockConnectionLost,
      connected: !mockConnectionLost,
      reconnect: mockReconnect,
      onMove: mockOnMove,
      onNavigate: mockOnNavigate,
      handleAction: mockHandleAction,
      initNewSession: vi.fn(),
      lastLog: null,
      chatMessages: [],
      sendChat: vi.fn(),
      gameEndData: mockGameEndData,
      physicalReminder: mockPhysicalReminder,
      physicalEngineError: mockPhysicalEngineError,
      // 新覆盖的「非本地对局认输成功」路径会调用它(GamePage.tsx 里未包在 try 里);
      // 缺了这一项此前从未被真调用过,加上后只是补全 mock、不改任何断言。
      clearPhysicalEngineError: vi.fn(),
      acknowledgePaintedNode: mockAcknowledgePaintedNode,
    };
  },
}));

// --- Fixtures ----------------------------------------------------------------

const basePlayer = { player_subtype: '', calculated_rank: null, periods_used: 0, main_time_used: 0 };

const makeGameState = (overrides: Partial<GameState> & { players_info: GameState['players_info'] }): GameState => ({
  game_id: 'test-game',
  board_size: [19, 19],
  komi: 6.5,
  handicap: 0,
  ruleset: '日本',
  current_node_id: 5,
  current_node_index: 5,
  history: [],
  player_to_move: 'B',
  stones: [],
  last_move: null,
  prisoner_count: { B: 0, W: 0 },
  analysis: null,
  commentary: '',
  is_root: false,
  is_pass: false,
  end_result: null,
  children: [],
  ghost_stones: [],
  note: '',
  ui_state: {
    show_children: false, show_dots: false, show_hints: false, show_policy: false,
    show_ownership: false, show_move_numbers: false, show_coordinates: true, zen_mode: false,
  },
  language: 'zh',
  ...overrides,
});

// Factored out (not just inlined in renderPage) so the dismiss→reopen cycle test below can
// call `rerender(pageTree())` with the identical element tree after mutating a mock value —
// same container, same component identity, only the mocked hook return values change.
let testNavigate: ReturnType<typeof useNavigate> | null = null;
const NavigationProbe = () => {
  testNavigate = useNavigate();
  return null;
};

const pageTree = (initial = '/kiosk/play/ai/game/test-session') => (
  <ThemeProvider theme={kioskTheme}>
    <MemoryRouter initialEntries={[initial]}>
      <NavigationProbe />
      <Routes>
        <Route path="/kiosk/play/pvp/local/game/:sessionId" element={<GamePage />} />
        <Route path="/kiosk/play/ai/game/:sessionId" element={<GamePage />} />
        <Route path="/kiosk/play/cross-platform/game/:sessionId" element={<GamePage />} />
        <Route path="/kiosk/play/pvp/room/:sessionId" element={<GamePage />} />
        <Route path="/kiosk/play/pvp/lobby" element={<div>PVP_LOBBY</div>} />
        <Route path="/kiosk/play/cross-platform/ogs" element={<div>OGS_HOME</div>} />
        <Route path="/kiosk/play" element={<div>PLAY_PAGE</div>} />
        <Route path="/kiosk/research" element={<div>RESEARCH_PAGE</div>} />
      </Routes>
    </MemoryRouter>
  </ThemeProvider>
);

const renderPage = (initial?: string) => render(pageTree(initial));

describe('GamePage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockIsVisionEnabled = false;
    geometryState.phase = 'ready'; geometryState.revision = 3; geometryState.loaded = true;
    geometryState.recognitionReady = true;
    mockCameraConnected = true; mockRecognitionReady = true;
    mockRefreshStatus.mockImplementation(async () => currentVisionStatus());
    mockGeometryRefresh.mockImplementation(async () => ({ phase: geometryState.phase, session_calibrated: geometryState.phase === 'ready', geometry_revision: geometryState.revision, capabilities: { camera_ready: true, geometry_ready: geometryState.phase === 'ready', recognition_ready: true, model_ready: true } }));
    mockRetryBind.mockResolvedValue(true);
    mockRelocate.mockResolvedValue(undefined);
    vi.spyOn(API, 'getState').mockImplementation(async id => ({ session_id: id, state: mockGameState! }));
    mockVisionLoaded = true;
    mockLatestEvent = null;
    mockBindState = 'ready';
    mockSyncEvents = [];
    mockPoseLocked = true;
    mockPhysicalReminder = null;
    mockPhysicalEngineError = null;
    mockConnectionLost = null;
    strictBox.value = false;
    mockSessionError = null;
    mockGameEndData = null;
    testNavigate = null;
    capturedBoardProps.current = null;
    capturedSessionOptions.current = null;
    capturedControlPanelProps.current = null;
    mockCalibrate.mockClear().mockResolvedValue({});
    sessionStorage.clear();
    localStorage.clear();
    readActiveSession.mockReturnValue(null);
    mockLadderStatus.mockReset();
    __resetKioskActivityStorageForTests();
  });

  it('enters the game after its initial loading render without changing hook order', () => {
    mockGameState = undefined;
    const { rerender } = renderPage();
    expect(screen.getByTestId('game-loading')).toBeInTheDocument();

    mockGameState = makeGameState({
      players_info: {
        B: { ...basePlayer, player_type: 'player:human', name: '黑方' },
        W: { ...basePlayer, player_type: 'player:ai', name: 'AI' },
      },
    });
    rerender(pageTree());

    expect(screen.getByTestId('board')).toBeInTheDocument();
  });

  it('renders authoritative ranked settlement feedback after end_result', async () => {
    const status = (rung: number) => ({
      view_state: 'ready' as const,
      placement_state: { phase: 'placed' as const, rung: { rung, rank_name: `${rung}级`, certification_status: 'certified' as const, availability: 'available' as const, route: 'server' as const } },
      current_opponent: null, recent_ranked_results: ['win' as const], net_score: 0 as const, pending_settlement: false,
    });
    sessionStorage.setItem('ai-ladder-before:test-session', JSON.stringify({ identity: '1', status: status(17) }));
    mockLadderStatus.mockResolvedValue(status(18));
    mockGameState = makeGameState({
      game_type: 'ai_ladder_ranked', end_result: 'B+R',
      players_info: { B: { ...basePlayer, player_type: 'player:human', name: '张三' }, W: { ...basePlayer, player_type: 'player:ai', name: 'AI' } },
    });
    renderPage();
    expect(await screen.findByText('升级：18级')).toBeInTheDocument();
    expect(mockLadderStatus).toHaveBeenCalledWith('mock-token', expect.any(AbortSignal));
  });

  it('never renders the TEMP DEBUG vision-stream <img>', () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({
      players_info: {
        B: { ...basePlayer, player_type: 'player:human', name: '张三' },
        W: { ...basePlayer, player_type: 'player:ai', name: 'KataGo' },
      },
    });
    renderPage();
    expect(document.querySelector('img[src="/api/v1/vision/stream"]')).toBeNull();
  });

  it('local screen confirmation selects repeatedly and only submits the last point', async () => {
    localStorage.setItem('kiosk_play_on_board', 'false');
    mockGameState = makeGameState({ game_type: 'pvp_local', local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human', name: '张三' }, W: { ...basePlayer, player_type: 'player:human', name: '李四' } } });
    const confirm = vi.spyOn(API, 'confirmLocalMove').mockResolvedValue({ accepted: true, session_id: 'test-session', state: mockGameState });
    const ready = vi.spyOn(API, 'readyLocalGame').mockResolvedValue({ session_id: 'test-session', state: mockGameState });
    renderPage();
    await act(async () => { await capturedBoardProps.current?.onMove?.(3, 3); });
    await act(async () => { await capturedBoardProps.current?.onMove?.(4, 5); });
    expect(mockOnMove).not.toHaveBeenCalled();
    expect(confirm).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /确认落子/ }));
    await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
    expect(confirm.mock.calls[0][0]).toMatchObject({ session_id: 'test-session', expected_game_id: 'test-game', expected_node_id: 5, color: 'B', input: 'screen', coords: [4, 5] });
    expect(mockPlaySound).not.toHaveBeenCalled();
    expect(mockAcknowledgePaintedNode).not.toHaveBeenCalled(); // Board owns the real paint acknowledgement.
    confirm.mockRestore();
    ready.mockRestore();
  });



  it('cold physical-session startup waits for hardware status without declaring screen readiness', () => {
    mockVisionLoaded = false;
    geometryState.loaded = false;
    mockPoseLocked = false;
    readActiveSession.mockReturnValue({ route: '/kiosk/play/ai/game/test-session', onBoard: true });
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 0, end_result: null,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const ready = vi.spyOn(API, 'readyLocalGame').mockResolvedValue({ session_id: 'test-session', state: mockGameState });
    renderPage();
    expect(ready).not.toHaveBeenCalled();
    expect(screen.getByText('正在准备实体盘')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /准备中/ })).toBeDisabled();
    ready.mockRestore();
  });
  it('a refreshed legacy local game keeps physical intent while device status is unknown', () => {
    mockVisionLoaded = false; mockPoseLocked = false;
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const ready = vi.spyOn(API, 'readyLocalGame');
    renderPage('/kiosk/play/pvp/local/game/test-session');
    expect(ready).not.toHaveBeenCalled();
    expect(screen.getByText('正在准备实体盘')).toBeInTheDocument();
    ready.mockRestore();
  });
  it('failed physical local preparation offers bind retry without confirming a move', async () => {
    mockIsVisionEnabled = true;
    mockPoseLocked = false;
    mockBindState = 'error';
    mockGameState = makeGameState({ game_type: 'pvp_local', end_result: null,
      local_confirmation: { enabled: true, status: 'idle', reason: 'unavailable' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const confirm = vi.spyOn(API, 'confirmLocalMove');
    renderPage();
    fireEvent.click(screen.getByRole('button', { name: /重新检查/ }));
    await waitFor(() => expect(mockRetryBind).toHaveBeenCalledTimes(1));
    expect(confirm).not.toHaveBeenCalled();
    confirm.mockRestore();
  });
  it('normal initial physical preparation does not require recovery after its automatic bind succeeds', () => {
    mockIsVisionEnabled = true; mockPoseLocked = false; mockBindState = 'preparing';
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 0,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const view = renderPage('/kiosk/play/pvp/local/game/test-session');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByText('正在准备实体盘')).toBeInTheDocument();
    mockPoseLocked = true; mockBindState = 'ready';
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByText('轮到你落子')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: '停一手' }).some(b => !(b as HTMLButtonElement).disabled)).toBe(true);
    expect(mockRetryBind).not.toHaveBeenCalled();
  });

  it.each(['camera', 'recognition'] as const)('keeps a local game and disables physical input during a %s interruption, then starts a fresh confirmation', async (device) => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const view = renderPage('/kiosk/play/pvp/local/game/test-session');
    const board = screen.getByTestId('board');
    const bind = vi.spyOn(API, 'visionBind').mockResolvedValue(undefined);
    const confirm = vi.spyOn(API, 'confirmLocalMove').mockImplementation(async () => ({ accepted: true, session_id: 'test-session', state: mockGameState! }));
    try {
      if (device === 'camera') mockCameraConnected = false;
      mockRecognitionReady = false; geometryState.recognitionReady = false; mockPoseLocked = false;
      mockGameState = { ...mockGameState, local_confirmation: { enabled: true, status: 'idle', reason: 'unavailable' } };
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      expect(screen.getByTestId('board')).toBe(board);
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(screen.getAllByRole('button', { name: /停一手/ }).every(b => (b as HTMLButtonElement).disabled)).toBe(true);
      expect(screen.getByRole('button', { name: /准备中/ })).toBeDisabled();
      expect(confirm).not.toHaveBeenCalled();
      expect(mockCalibrate).not.toHaveBeenCalled();

      mockCameraConnected = true; mockRecognitionReady = true; geometryState.recognitionReady = true; mockPoseLocked = true;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      expect(screen.getByTestId('board')).toBe(board);
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: /重新确认/ }));
      await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
      expect(bind).toHaveBeenCalledWith('test-session');
      expect(bind.mock.invocationCallOrder[0]).toBeLessThan(confirm.mock.invocationCallOrder[0]);
      expect(confirm.mock.calls[0][0]).toMatchObject({ session_id: 'test-session', expected_game_id: 'test-game', expected_node_id: 5, input: 'physical', coords: null });
      expect(mockRetryBind).not.toHaveBeenCalled();
    } finally { bind.mockRestore(); confirm.mockRestore(); }
  });

  it('camera-only loss does not open full recalibration for an admitted AI game', () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ players_info: {
      B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:ai' },
    } });
    const view = renderPage();
    const board = screen.getByTestId('board');
    mockCameraConnected = false; mockRecognitionReady = false; mockPoseLocked = false;
    view.rerender(pageTree());
    expect(screen.getByTestId('board')).toBe(board);
    expect(screen.queryByText('棋盘可能被移动')).not.toBeInTheDocument();
    expect(mockCalibrate).not.toHaveBeenCalled();
  });
  it('does not carry an interrupted reference into a replacement game in the same session', () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const view = renderPage('/kiosk/play/pvp/local/game/test-session');
    mockCameraConnected = false; mockRecognitionReady = false; mockPoseLocked = false;
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    mockCameraConnected = true; mockRecognitionReady = true; mockPoseLocked = true;
    mockGameState = { ...mockGameState, game_id: 'replacement-game', local_confirmation: { enabled: true, status: 'idle', reason: 'unavailable' } };
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    expect(screen.getByRole('dialog')).toHaveTextContent('恢复实体盘识别');
    expect(screen.getAllByRole('button', { name: /停一手/, hidden: true }).every(b => (b as HTMLButtonElement).disabled)).toBe(true);
  });
  it('restores the existing recovery entry if a fresh confirmation after interruption still fails', async () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const view = renderPage('/kiosk/play/pvp/local/game/test-session');
    mockCameraConnected = false; mockRecognitionReady = false; mockPoseLocked = false;
    mockGameState = { ...mockGameState, local_confirmation: { enabled: true, status: 'idle', reason: 'unavailable' } };
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    mockCameraConnected = true; mockRecognitionReady = true; mockPoseLocked = true;
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    const bind = vi.spyOn(API, 'visionBind').mockRejectedValue(new Error('reference unavailable'));
    try {
      fireEvent.click(screen.getByRole('button', { name: /重新确认/ }));
      expect(await screen.findByRole('dialog')).toHaveTextContent('恢复实体盘识别');
      expect(screen.getByRole('button', { name: '重新检查' })).toBeInTheDocument();
      expect(mockCalibrate).not.toHaveBeenCalled();
    } finally { bind.mockRestore(); }
  });
  it('ignores a pre-interruption confirmation reply and uses a new request for the next window', async () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const stale = { ...mockGameState, local_confirmation: { enabled: true, status: 'idle' as const, reason: 'unavailable' as const } };
    let resolve!: (response: { accepted: boolean; session_id: string; state: GameState }) => void;
    const bind = vi.spyOn(API, 'visionBind').mockResolvedValue(undefined);
    const confirm = vi.spyOn(API, 'confirmLocalMove').mockReturnValueOnce(new Promise(r => { resolve = r; }))
      .mockResolvedValue({ accepted: true, session_id: 'test-session', state: mockGameState });
    try {
      const view = renderPage('/kiosk/play/pvp/local/game/test-session');
      fireEvent.click(screen.getByRole('button', { name: /确认落子/ }));
      await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1));
      const previousRequest = confirm.mock.calls[0][0].request_id;
      mockCameraConnected = false; mockRecognitionReady = false; mockPoseLocked = false;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      mockCameraConnected = true; mockRecognitionReady = true; mockPoseLocked = true;
      mockGameState = stale;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      await act(async () => resolve({ accepted: false, session_id: 'test-session', state: stale }));
      expect(mockSetGameState).not.toHaveBeenCalledWith(stale);
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: /重新确认/ }));
      await waitFor(() => expect(confirm).toHaveBeenCalledTimes(2));
      expect(confirm.mock.calls[1][0].request_id).not.toBe(previousRequest);
    } finally { bind.mockRestore(); confirm.mockRestore(); }
  });
  it('does not open a confirmation window from a bind that finishes after interruption', async () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    let resolveBind!: () => void;
    const bind = vi.spyOn(API, 'visionBind').mockReturnValueOnce(new Promise(r => { resolveBind = r; }));
    const confirm = vi.spyOn(API, 'confirmLocalMove').mockResolvedValue({ accepted: false, session_id: 'test-session', state: mockGameState });
    try {
      const view = renderPage('/kiosk/play/pvp/local/game/test-session');
      fireEvent.click(screen.getByRole('button', { name: /确认落子/ }));
      await waitFor(() => expect(bind).toHaveBeenCalledTimes(1));
      mockCameraConnected = false; mockRecognitionReady = false; mockPoseLocked = false;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      mockCameraConnected = true; mockRecognitionReady = true; mockPoseLocked = true;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      await act(async () => resolveBind());
      expect(confirm).not.toHaveBeenCalled();
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    } finally { bind.mockRestore(); confirm.mockRestore(); }
  });
  it.each([
    ['bind', 'invalid'], ['bind', 'revision'], ['confirm', 'invalid'], ['confirm', 'revision'],
  ] as const)('invalidates a pending %s at the %s physical geometry boundary', async (pending, boundary) => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const stale = { ...mockGameState, current_node_id: 6, current_node_index: 6 };
    let resolveBind!: () => void;
    let resolveConfirm!: (response: { accepted: boolean; session_id: string; state: GameState }) => void;
    const bind = vi.spyOn(API, 'visionBind').mockResolvedValue(undefined);
    const confirm = vi.spyOn(API, 'confirmLocalMove').mockResolvedValue({ accepted: true, session_id: 'test-session', state: stale });
    if (pending === 'bind') bind.mockReturnValueOnce(new Promise(r => { resolveBind = r; }));
    else confirm.mockReturnValueOnce(new Promise(r => { resolveConfirm = r; }));
    try {
      const view = renderPage('/kiosk/play/pvp/local/game/test-session');
      fireEvent.click(screen.getByRole('button', { name: /确认落子/ }));
      await waitFor(() => expect(pending === 'bind' ? bind : confirm).toHaveBeenCalledTimes(1));
      if (boundary === 'invalid') geometryState.phase = 'degraded';
      else geometryState.revision = 4;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      // Repeated unavailable polls retain the same recovery requirement.
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      expect(screen.getByRole('dialog')).toHaveTextContent('恢复实体盘识别');
      if (pending === 'bind') await act(async () => resolveBind());
      else await act(async () => resolveConfirm({ accepted: true, session_id: 'test-session', state: stale }));
      if (pending === 'bind') expect(confirm).not.toHaveBeenCalled();
      expect(mockSetGameState).not.toHaveBeenCalledWith(stale);
      expect(screen.getByRole('dialog')).toHaveTextContent('恢复实体盘识别');
      expect(screen.getAllByRole('button', { name: /停一手/, hidden: true }).every(b => (b as HTMLButtonElement).disabled)).toBe(true);
      expect(mockRetryBind).not.toHaveBeenCalled();
    } finally { bind.mockRestore(); confirm.mockRestore(); }
  });
  it.each(['bind', 'confirm'] as const)('invalidates a pending %s on a second device interruption before reconfirmation finishes', async (pending) => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const stale = { ...mockGameState, current_node_id: 6, current_node_index: 6 };
    let resolveBind!: () => void;
    let resolveConfirm!: (response: { accepted: boolean; session_id: string; state: GameState }) => void;
    const bind = vi.spyOn(API, 'visionBind').mockResolvedValue(undefined);
    const confirm = vi.spyOn(API, 'confirmLocalMove').mockResolvedValue({ accepted: true, session_id: 'test-session', state: stale });
    if (pending === 'bind') bind.mockReturnValueOnce(new Promise(r => { resolveBind = r; }));
    else confirm.mockReturnValueOnce(new Promise(r => { resolveConfirm = r; }));
    try {
      const view = renderPage('/kiosk/play/pvp/local/game/test-session');
      mockCameraConnected = false; mockRecognitionReady = false; mockPoseLocked = false;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      mockCameraConnected = true; mockRecognitionReady = true; mockPoseLocked = true;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      fireEvent.click(screen.getByRole('button', { name: /确认落子/ }));
      await waitFor(() => expect(pending === 'bind' ? bind : confirm).toHaveBeenCalledTimes(1));
      // The first interruption is still awaiting this explicit reconfirmation.
      mockCameraConnected = false; mockRecognitionReady = false; mockPoseLocked = false;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      mockCameraConnected = true; mockRecognitionReady = true; mockPoseLocked = true;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      if (pending === 'bind') await act(async () => resolveBind());
      else await act(async () => resolveConfirm({ accepted: true, session_id: 'test-session', state: stale }));
      if (pending === 'bind') expect(confirm).not.toHaveBeenCalled();
      expect(mockSetGameState).not.toHaveBeenCalledWith(stale);
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: /确认落子/ })).toBeEnabled();
    } finally { bind.mockRestore(); confirm.mockRestore(); }
  });
  it('refreshing a three-move local game with degraded geometry preserves identity and blocks confirmation', async () => {
    mockIsVisionEnabled = true;
    mockPoseLocked = false;
    geometryState.phase = 'degraded';
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3, current_node_id: 8,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human', name: '小明' }, W: { ...basePlayer, player_type: 'player:human', name: '小红' } } });
    const original = mockGameState;
    const view = renderPage('/kiosk/play/pvp/local/game/test-session');
    expect(screen.getByRole('dialog')).toHaveTextContent('恢复实体盘识别');
    expect(screen.getByRole('dialog')).toHaveTextContent('已确认');
    expect(screen.queryByText('仍要继续')).not.toBeInTheDocument();
    expect(screen.queryByTestId('calib-screen')).not.toBeInTheDocument();
    expect(screen.getByTestId('board')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /停一手/, hidden: true }).every(b => (b as HTMLButtonElement).disabled)).toBe(true);
    expect(mockGameState).toBe(original);
    expect(mockSetSessionId).toHaveBeenLastCalledWith('test-session');
    // Status polling alone must not rebind or clear the recovery latch.
    geometryState.phase = 'ready'; mockPoseLocked = true;
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    expect(mockRetryBind).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: '对齐外框' }));
    await waitFor(() => expect(mockRelocate).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(mockRetryBind).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(mockGameState).toBe(original);
  });
  it('an unavailable existing reference blocks recovery even if geometry and pose still appear ready', () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3,
      local_confirmation: { enabled: true, status: 'idle', reason: 'unavailable' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    renderPage('/kiosk/play/pvp/local/game/test-session');
    expect(screen.getByRole('dialog')).toHaveTextContent('恢复实体盘识别');
    expect(screen.getAllByRole('button', { name: /停一手/, hidden: true }).every(b => (b as HTMLButtonElement).disabled)).toBe(true);
    expect(mockRetryBind).not.toHaveBeenCalled();
  });
  it('successful recovery reads the authoritative original state before removing its unavailable blocker', async () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3,
      local_confirmation: { enabled: true, status: 'idle', reason: 'unavailable' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const recovered = { ...mockGameState, local_confirmation: { enabled: true, status: 'idle' as const, reason: null } };
    vi.mocked(API.getState).mockResolvedValue({ session_id: 'test-session', state: recovered });
    renderPage('/kiosk/play/pvp/local/game/test-session');
    fireEvent.click(screen.getByRole('button', { name: '重新检查' }));
    await waitFor(() => expect(mockSetGameState).toHaveBeenCalledWith(recovered));
    expect(API.getState).toHaveBeenCalledWith('test-session', 'mock-token');
    expect(mockOnMove).not.toHaveBeenCalled();
  });
  it('one recovery click finishes after bind publishes pose readiness despite an earlier stale pose poll', async () => {
    mockIsVisionEnabled = true; mockPoseLocked = false;
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    let resolveState!: (value: { session_id: string; state: GameState }) => void;
    vi.mocked(API.getState).mockReturnValueOnce(new Promise(r => { resolveState = r; }));
    let bound = false;
    mockRetryBind.mockImplementationOnce(async () => { bound = true; return true; });
    const view = renderPage('/kiosk/play/pvp/local/game/test-session');
    mockRefreshStatus.mockImplementation(async () => {
      mockPoseLocked = bound;
      view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
      return currentVisionStatus();
    });
    fireEvent.click(screen.getByRole('button', { name: '重新检查' }));
    await waitFor(() => expect(API.getState).toHaveBeenCalledTimes(1));
    // The ordinary poll still carries the pre-bind, unlocked pose while GET state is pending.
    mockPoseLocked = false;
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    await act(async () => resolveState({ session_id: 'test-session', state: mockGameState! }));
    // A later normal poll is ready; no second user click or bind is permitted.
    mockPoseLocked = true;
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    expect(screen.getAllByRole('button', { name: /停一手/, hidden: true }).some(b => !(b as HTMLButtonElement).disabled)).toBe(true);
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(mockRetryBind).toHaveBeenCalledTimes(1);
    expect(mockRefreshStatus).toHaveBeenCalledTimes(2);
  });
  it('local full calibration replaces visible content within the original game and returns to recovery', async () => {
    mockIsVisionEnabled = true; mockPoseLocked = false; geometryState.phase = 'degraded';
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    renderPage('/kiosk/play/pvp/local/game/test-session');
    fireEvent.click(screen.getByRole('button', { name: '空盘标定' }));
    expect(screen.getByTestId('calib-screen')).toBeInTheDocument();
    expect(mockSetSessionId).toHaveBeenCalledTimes(1);
    expect(mockCalibrate).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: '返回原局' }));
    expect(screen.getByRole('dialog')).toHaveTextContent('恢复实体盘识别');
    expect(mockSetSessionId).toHaveBeenCalledTimes(1);
  });
  it('a bind response for an earlier geometry revision cannot clear newer recovery', async () => {
    mockIsVisionEnabled = true; geometryState.phase = 'degraded';
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    let resolve!: (ready: boolean) => void;
    mockRetryBind.mockReturnValueOnce(new Promise<boolean>(r => { resolve = r; }));
    const view = renderPage('/kiosk/play/pvp/local/game/test-session');
    geometryState.phase = 'ready';
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    fireEvent.click(screen.getByRole('button', { name: '重新检查' }));
    await waitFor(() => expect(mockRetryBind).toHaveBeenCalledTimes(1));
    geometryState.revision = 4;
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    await act(async () => resolve(true));
    expect(screen.getAllByRole('button', { name: /停一手/, hidden: true }).every(b => (b as HTMLButtonElement).disabled)).toBe(true);
  });
  it('geometry revision change blocks a local game even while pose status still says locked', () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ game_type: 'pvp_local', current_node_index: 3,
      local_confirmation: { enabled: true, status: 'idle' },
      players_info: { B: { ...basePlayer, player_type: 'player:human' }, W: { ...basePlayer, player_type: 'player:human' } } });
    const view = renderPage('/kiosk/play/pvp/local/game/test-session');
    geometryState.revision = 4;
    view.rerender(pageTree('/kiosk/play/pvp/local/game/test-session'));
    expect(screen.getByRole('dialog')).toHaveTextContent('恢复实体盘识别');
    expect(mockRetryBind).not.toHaveBeenCalled();
  });
  it('实体盘对局页不显示重置识别按钮', () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({
      players_info: {
        B: { ...basePlayer, player_type: 'player:human', name: '张三' },
        W: { ...basePlayer, player_type: 'player:ai', name: 'KataGo' },
      },
    });
    renderPage();
    expect(screen.queryByRole('button', { name: /重置识别/ })).toBeNull();
  });

  describe('AI placement status in the right rail', () => {
    const aiGame = (overrides: Partial<GameState> = {}) => makeGameState({
      players_info: {
        B: { ...basePlayer, player_type: 'player:human', name: '张三' },
        W: { ...basePlayer, player_type: 'player:ai', name: 'KataGo' },
      },
      player_to_move: 'B',
      last_move: [3, 3],
      end_result: null,
      ...overrides,
    });

    it('moves the player:ai instruction into .ghint and removes the board-covering banner', async () => {
      mockIsVisionEnabled = true;
      mockGameState = aiGame();
      renderPage();
      expect(screen.queryByTestId('ai-move-banner')).toBeNull();
      expect(await waitFor(() => document.querySelector('.ghint'))).toHaveTextContent('D4');
    });

    it('also supports the bare "ai" literal', async () => {
      mockIsVisionEnabled = true;
      mockGameState = aiGame({
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '张三' },
          W: { ...basePlayer, player_type: 'ai', name: 'KataGo' },
        },
      });
      renderPage();
      expect(await waitFor(() => document.querySelector('.ghint'))).toHaveTextContent('D4');
    });

    it('does not show the instruction for screen-only play', () => {
      mockIsVisionEnabled = false;
    geometryState.phase = 'ready'; geometryState.revision = 3; geometryState.loaded = true;
    mockRefreshStatus.mockImplementation(async () => currentVisionStatus());
    mockGeometryRefresh.mockImplementation(async () => ({ phase: geometryState.phase, session_calibrated: geometryState.phase === 'ready', geometry_revision: geometryState.revision, capabilities: { camera_ready: true, geometry_ready: geometryState.phase === 'ready', recognition_ready: true, model_ready: true } }));
    mockRetryBind.mockResolvedValue(true);
    mockRelocate.mockResolvedValue(undefined);
    vi.spyOn(API, 'getState').mockImplementation(async id => ({ session_id: id, state: mockGameState! }));
      mockGameState = aiGame();
      renderPage();
      expect(document.querySelector('.ghint')).not.toHaveTextContent('D4');
    });

    it('matching versioned synced clears the instruction even when a later unrelated event is in the same batch', async () => {
      mockIsVisionEnabled = true;
      mockGameState = aiGame({ current_node_id: 41 });
      const priorWindow = Array.from({ length: 100 }, (_, seq) => ({ seq, type: 'board_diff', data: {} }));
      mockSyncEvents = priorWindow;
      const view = renderPage();
      expect(await waitFor(() => document.querySelector('.ghint'))).toHaveTextContent('D4');

      mockSyncEvents = [
        ...priorWindow.slice(2),
        { seq: 100, type: 'synced', data: { expected_node_id: 41 } },
        { seq: 101, type: 'board_diff', data: {} },
      ];
      view.rerender(pageTree());
      await waitFor(() => expect(document.querySelector('.ghint')).not.toHaveTextContent('D4'));
    });

    it('an acknowledgement arriving before game_update prevents a stale instruction', async () => {
      mockIsVisionEnabled = true;
      mockGameState = aiGame({ current_node_id: 40, player_to_move: 'W', last_move: [10, 10] });
      mockSyncEvents = [{ seq: 200, type: 'synced', data: { expected_node_id: 41 } }];
      const view = renderPage();
      await act(async () => undefined);

      // The game-state socket may learn the authoritative game_id after vision has
      // already acknowledged the node. A game_id change must not discard that ack.
      mockGameState = aiGame({ game_id: 'late-game-id', current_node_id: 41 });
      view.rerender(pageTree());
      await act(async () => undefined);
      expect(document.querySelector('.ghint')).not.toHaveTextContent('D4');
    });

    it.each([
      ['stale', { seq: 300, type: 'synced', data: { expected_node_id: 40 } }],
      ['different node', { seq: 301, type: 'synced', data: { expected_node_id: 42 } }],
      ['unversioned', { seq: 302, type: 'synced', data: {} }],
    ])('%s synced does not clear the current instruction', async (_label, event) => {
      mockIsVisionEnabled = true;
      mockGameState = aiGame({ current_node_id: 41 });
      const view = renderPage();
      expect(await waitFor(() => document.querySelector('.ghint'))).toHaveTextContent('D4');
      mockSyncEvents = [event];
      view.rerender(pageTree());
      await act(async () => undefined);
      expect(document.querySelector('.ghint')).toHaveTextContent('D4');
    });

    it('hides a stale instruction synchronously when game_id changes and clears on game end', async () => {
      mockIsVisionEnabled = true;
      mockGameState = aiGame({ current_node_id: 41 });
      const view = renderPage();
      expect(await waitFor(() => document.querySelector('.ghint'))).toHaveTextContent('D4');

      mockGameState = aiGame({ game_id: 'new-game', current_node_id: 0, player_to_move: 'W', last_move: null });
      view.rerender(pageTree());
      expect(document.querySelector('.ghint')).not.toHaveTextContent('D4');

      mockGameState = aiGame({ game_id: 'new-game', current_node_id: 1, end_result: 'B+R' });
      view.rerender(pageTree());
      await act(async () => undefined);
      expect(document.querySelector('.ghint')).not.toHaveTextContent('D4');
    });

    it('clears on session change instead of relabeling the old game state for the new session', async () => {
      mockIsVisionEnabled = true;
      mockGameState = aiGame({ current_node_id: 41 });
      renderPage();
      expect(await waitFor(() => document.querySelector('.ghint'))).toHaveTextContent('D4');

      act(() => testNavigate?.('/kiosk/play/ai/game/next-session'));
      await waitFor(() => expect(document.querySelector('.ghint')).not.toHaveTextContent('D4'));
    });
  });

  describe('both-human PVP — aiColor===null suppresses every AI surface', () => {
    it('renders no ai-move-banner even when vision is enabled and a last move exists', () => {
      mockIsVisionEnabled = true;
      mockGameState = makeGameState({
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '张三' },
          W: { ...basePlayer, player_type: 'player:human', name: '李四' },
        },
        player_to_move: 'B',
        last_move: [3, 3],
        end_result: null,
      });
      renderPage();
      // The coordinate-hint effect fires (B is 'player:human' and it's B's turn), so
      // The placement status itself would be non-null — proving suppression is the render-time
      // `aiColor !== null` gate, not merely an absent banner label.
      expect(screen.queryByTestId('ai-move-banner')).toBeNull();
    });

    it('no ai-thinking surface renders for PVP either (B1.4 gates the state-A surface on the same aiColor===null / showThinking===false)', () => {
      mockIsVisionEnabled = true;
      mockGameState = makeGameState({
        players_info: {
          B: { ...basePlayer, player_type: 'human', name: '张三' },
          W: { ...basePlayer, player_type: 'human', name: '李四' },
        },
        player_to_move: 'W',
        last_move: [3, 3],
        end_result: null,
      });
      renderPage();
      expect(screen.queryByTestId('ai-thinking')).toBeNull();
      expect(screen.queryByTestId('ai-move-banner')).toBeNull();
    });

    it('passes playerColor=null to Board when both players are human (HvH) — touchscreen fallback must work for BOTH colors', () => {
      mockGameState = makeGameState({
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '张三' },
          W: { ...basePlayer, player_type: 'player:human', name: '李四' },
        },
        player_to_move: 'W',
        end_result: null,
      });
      renderPage();
      expect(capturedBoardProps.current?.playerColor).toBeNull();
    });
  });

  describe('deriveAiTurnState — single-owner AI-turn arbitration (unit)', () => {
    const aiGameState = makeGameState({
      players_info: {
        B: { ...basePlayer, player_type: 'player:human', name: '张三' },
        W: { ...basePlayer, player_type: 'player:ai', name: 'KataGo' },
      },
      player_to_move: 'W',
      end_result: null,
    });

    it('aiColor accepts the "player:ai" literal', () => {
      expect(deriveAiTurnState(aiGameState, null).aiColor).toBe('W');
    });

    it('aiColor accepts the bare "ai" literal', () => {
      const gs = makeGameState({
        players_info: {
          B: { ...basePlayer, player_type: 'human', name: '张三' },
          W: { ...basePlayer, player_type: 'ai', name: 'KataGo' },
        },
        player_to_move: 'W',
      });
      expect(deriveAiTurnState(gs, null).aiColor).toBe('W');
    });

    it('both-human PVP yields aiColor===null and aiThinking/showThinking are always false', () => {
      const pvp = makeGameState({
        players_info: {
          B: { ...basePlayer, player_type: 'human', name: '张三' },
          W: { ...basePlayer, player_type: 'human', name: '李四' },
        },
        player_to_move: 'W',
      });
      const state = deriveAiTurnState(pvp, null);
      expect(state.aiColor).toBeNull();
      expect(state.aiThinking).toBe(false);
      expect(state.showThinking).toBe(false);
    });

    it('aiThinking is true on the AI turn with no move_pending event', () => {
      const state = deriveAiTurnState(aiGameState, null);
      expect(state.aiThinking).toBe(true);
      expect(state.showThinking).toBe(true);
    });

    it('showThinking is suppressed while the physical layer is confirming (move_pending), even though aiThinking stays true', () => {
      const state = deriveAiTurnState(aiGameState, 'move_pending');
      expect(state.aiThinking).toBe(true);
      expect(state.physicalConfirming).toBe(true);
      expect(state.showThinking).toBe(false);
    });

    it('aiThinking is false once the game has ended', () => {
      const ended = { ...aiGameState, end_result: 'B+4.5' };
      const state = deriveAiTurnState(ended, null);
      expect(state.aiThinking).toBe(false);
      expect(state.showThinking).toBe(false);
    });
  });

  describe('activeSession write-on-load / clear-on-end', () => {
    it('writes the active session with kind "game" for a live game', () => {
      mockGameState = makeGameState({
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '张三' },
          W: { ...basePlayer, player_type: 'player:ai', name: 'KataGo' },
        },
        end_result: null,
      });
      renderPage();
      expect(writeActiveSession).toHaveBeenCalledWith(
        expect.objectContaining({ kind: 'game', label: '张三 vs KataGo' })
      );
      expect(clearActiveSession).not.toHaveBeenCalled();
    });

    it('keeps the setup choice to play on screen when refreshing a 9-line game', () => {
      readActiveSession.mockReturnValue({
        kind: 'game', label: '两人', route: window.location.pathname, ts: 1, onBoard: false,
      });
      mockGameState = makeGameState({
        game_type: 'pvp_local', board_size: [9, 9], end_result: null,
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '' },
          W: { ...basePlayer, player_type: 'player:human', name: '' },
        },
      });

      renderPage();

      expect(writeActiveSession).toHaveBeenCalledWith(expect.objectContaining({ onBoard: false }));
    });

    it('clears the active session when the game has ended', () => {
      mockGameState = makeGameState({
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '张三' },
          W: { ...basePlayer, player_type: 'player:ai', name: 'KataGo' },
        },
        end_result: 'B+4.5',
      });
      renderPage();
      expect(clearActiveSession).toHaveBeenCalledWith('game');
      expect(writeActiveSession).not.toHaveBeenCalled();
    });
  });

  // --- B1.4: four GamePage states + consolidated board-loss surfaces ---------------

  const aiVsHuman = {
    B: { ...basePlayer, player_type: 'player:human', name: '张三' },
    W: { ...basePlayer, player_type: 'player:ai', name: 'KataGo' },
  };

  describe('State A — AI 思考中 (B1.4)', () => {
    it('shows ai-thinking when it is the AI turn with no move_pending event', () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, player_to_move: 'W', end_result: null });
      renderPage();
      expect(screen.getByTestId('ai-thinking')).toBeInTheDocument();
    });

    it('renders .kiosk-stepped-dot instead of CircularProgress SVG inside ai-thinking', () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, player_to_move: 'W', end_result: null });
      renderPage();
      const banner = screen.getByTestId('ai-thinking');
      expect(banner.querySelector('.kiosk-stepped-dot')).not.toBeNull();
      expect(banner.querySelector('.MuiCircularProgress-root')).toBeNull();
      expect(banner.querySelector('svg')).toBeNull();
    });

    it('hides ai-thinking while the physical layer is confirming (move_pending), per B1.3 showThinking', () => {
      mockLatestEvent = { type: 'move_pending', data: {} };
      mockGameState = makeGameState({ players_info: aiVsHuman, player_to_move: 'W', end_result: null });
      renderPage();
      expect(screen.queryByTestId('ai-thinking')).toBeNull();
    });
  });

  describe('State B — RecalibrationModal (B1.4)', () => {
    it('opens when pose is lost mid-game, and 重新标定 calls the shared calibration context', async () => {
      mockIsVisionEnabled = true;
      mockPoseLocked = true;
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      const view = renderPage();
      mockPoseLocked = false;
      view.rerender(pageTree());
      expect(screen.getByText('棋盘可能被移动')).toBeInTheDocument();
      fireEvent.click(screen.getByText('重新标定'));
      await waitFor(() => expect(mockCalibrate).toHaveBeenCalledWith('manual', 'test-session', mockGameState?.game_type));
    });

    it('is suppressed while the escalation dialog is open (escalation > recalibration)', () => {
      mockIsVisionEnabled = true;
      mockPoseLocked = false;
      mockPhysicalReminder = { kind: 'escalation', to_place: [[3, 3]], to_remove: [] };
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      renderPage();
      expect(screen.queryByText('棋盘可能被移动')).toBeNull();
    });

    // Review follow-up: guards the dismiss→reopen safety cycle. RecalibrationModal owns a
    // local `dismissed` flag (仍要继续 / Escape / backdrop) and GamePage remounts it via
    // `key={String(visionStatus.poseLocked)}` so a FRESH pose-loss always re-warns the
    // operator. Without this test, a future refactor that drops the `key` remount would
    // silently ship a "dismiss-forever" bug: the operator would never be re-warned after
    // the board moves again.
    it('re-opens on a fresh pose-loss after being dismissed and the board regaining lock', async () => {
      mockIsVisionEnabled = true;
      mockPoseLocked = true;
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      const view = renderPage();
      mockPoseLocked = false;
      view.rerender(pageTree());

      // 1. Initial pose-loss opens the modal.
      expect(screen.getByText('棋盘可能被移动')).toBeInTheDocument();

      // 2. Operator dismisses it (仍要继续) → closes.
      fireEvent.click(screen.getByText('仍要继续'));
      await waitFor(() => expect(screen.queryByText('棋盘可能被移动')).toBeNull());

      // 3. Board regains pose lock (poseLocked: false → true) → stays closed. This also
      // flips the remount `key` ("false" → "true"), so RecalibrationModal is torn down
      // and a fresh instance (dismissed=false) is mounted — but `open` is false here too,
      // so nothing should render.
      mockPoseLocked = true;
      view.rerender(pageTree());
      expect(screen.queryByText('棋盘可能被移动')).toBeNull();

      // 4. A NEW pose-loss (poseLocked: true → false) → key flips back to "false", forcing
      // another fresh remount whose local `dismissed` starts at false again. This MUST
      // reopen the modal — that's the safety property under test.
      mockPoseLocked = false;
      view.rerender(pageTree());
      expect(screen.getByText('棋盘可能被移动')).toBeInTheDocument();
    });
  });

  it('delegates verified physical recovery to the session state owner with the active game scope', async () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
    mockSyncEvents = [{ seq: 1, type: 'illegal_change', data: { positions: [], missing: [[1, 4, 2]] } }];
    const verified = { ok: true as const, recovery_id: 'r1', session_id: 'test-session', game_id: 'test-game', current_node_id: 16 };
    const verify = vi.spyOn(API, 'visionVerifySync').mockResolvedValue(verified);
    renderPage();
    fireEvent.click(await screen.findByRole('button', { name: '已按提示调整' }));
    await waitFor(() => expect(verify).toHaveBeenCalledWith('test-session', 'test-game'));
    expect(mockRefreshStateForRecovery).toHaveBeenCalledWith(verified);
    await waitFor(() => expect(screen.queryByText('盘面与对局不一致')).toBeNull());
    verify.mockRestore();
  });

  it('only offers physical adoption on the actual human turn', async () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null, player_to_move: 'W' });
    mockSyncEvents = [{ seq: 1, type: 'illegal_change', data: { positions: [[1, 4, 2]], missing: [] } }];
    const view = renderPage();
    expect(await screen.findByText('盘面与对局不一致')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /采纳为我的落子/ })).toBeNull();
    mockGameState = { ...mockGameState, current_node_id: 16, player_to_move: 'B' };
    mockSyncEvents = [...mockSyncEvents, { seq: 2, type: 'illegal_change', data: { positions: [[2, 1, 1]], missing: [] } }];
    view.rerender(pageTree());
    expect(await screen.findByRole('button', { name: /采纳为我的落子/ })).toBeEnabled();
  });

  it('can leave a physical board mismatch even when resignation fails', async () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
    mockSyncEvents = [{ seq: 1, type: 'illegal_change', data: { positions: [[16, 5, 2]], missing: [[14, 4, 2]] } }];
    mockHandleAction.mockRejectedValueOnce(new Error('platform disconnected'));
    renderPage();
    const exitMismatch = async () => {
      const mismatch = await screen.findByRole('dialog', { name: '盘面与对局不一致' });
      fireEvent.click(within(mismatch).getByRole('button', { name: '退出对局' }));
      return screen.findByRole('dialog', { name: /认输并退出/ });
    };

    const firstExit = await exitMismatch();
    expect(screen.queryByRole('dialog', { name: '盘面与对局不一致' })).toBeNull();
    fireEvent.click(within(firstExit).getByRole('button', { name: '取消' }));
    expect(mockHandleAction).not.toHaveBeenCalled();

    const secondExit = await exitMismatch();
    fireEvent.click(within(secondExit).getByRole('button', { name: '认输并退出' }));
    expect(await within(secondExit).findByText('认输没成')).toBeInTheDocument();
    fireEvent.click(within(secondExit).getByRole('button', { name: '先离开，不认输' }));
    expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
    expect(mockHandleAction).toHaveBeenCalledExactlyOnceWith('resign');
  });

  it('shows MoveConflictDialog for move_conflict, highlights candidates, and allows leaving the game cleanly', async () => {
    mockIsVisionEnabled = true;
    mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null, current_node_id: 5, player_to_move: 'B' });
    mockSyncEvents = [{
      seq: 1,
      type: 'move_conflict',
      data: {
        conflict_id: 'cf-page-1',
        candidates: [[8, 4, 1], [2, 13, 1]],
        color: 1,
        expected_node_id: 5,
        binding_epoch: 1,
        expected_revision: 2,
        observation_seq: 10,
      },
    }];
    renderPage();

    const conflictDialog = await screen.findByRole('dialog', { name: '检测到多个候选落子' });
    expect(within(conflictDialog).getByRole('button', { name: /E11/ })).toBeInTheDocument();
    expect(within(conflictDialog).getByRole('button', { name: /O17/ })).toBeInTheDocument();
    expect(within(conflictDialog).getByRole('button', { name: '确认落子' })).toBeDisabled();
    expect(screen.getAllByTestId('game-attention-marker')).toHaveLength(2);

    fireEvent.click(within(conflictDialog).getByRole('button', { name: '退出对局' }));
    const exitDialog = await screen.findByRole('dialog', { name: /认输并退出/ });
    expect(screen.queryByRole('dialog', { name: '检测到多个候选落子' })).toBeNull();
    fireEvent.click(within(exitDialog).getByRole('button', { name: '先离开，不认输' }));
    expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
  });

  describe('Board-loss consolidation — escalation + board_lost never both render (B1.4)', () => {
    it('suppresses the VisionSyncOverlay board-lost modal while the escalation dialog is up', async () => {
      vi.useFakeTimers();
      try {
        mockIsVisionEnabled = true;
        mockSyncEvents = [{ seq: 1, type: 'board_lost', data: {} }];
        mockPhysicalReminder = { kind: 'escalation', to_place: [[3, 3]], to_remove: [] };
        mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
        renderPage();
        await act(async () => { vi.advanceTimersByTime(10_000); });
        expect(screen.queryByText('棋盘检测异常')).toBeNull();
        expect(screen.getByText('物理棋盘长时间未跟上对局')).toBeInTheDocument();
      } finally {
        vi.useRealTimers();
      }
    });
  });

  describe('State C — 终局数子 (B1.4)', () => {
    it('celebrates a live counted human win once with sound and trophy animation', async () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      const view = renderPage();
      mockGameState = { ...mockGameState, end_result: 'B+4.5' };
      view.rerender(pageTree());
      await waitFor(() => expect(screen.getByTestId('result-trophy')).toHaveClass('game-win-trophy'));
      expect(mockPlaySound).toHaveBeenCalledWith('solved');
      view.rerender(pageTree());
      expect(mockPlaySound).toHaveBeenCalledTimes(1);
    });

    it('renders endgame-card + result-badge and forces Board analysisToggles.ownership=true', () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: 'B+4.5' });
      renderPage();
      expect(screen.getByTestId('endgame-card')).toBeInTheDocument();
      expect(screen.getByTestId('result-badge')).toBeInTheDocument();
      expect(capturedBoardProps.current?.analysisToggles?.ownership).toBe(true);
    });

    it('留在棋盘 hides the endgame-card locally and does NOT call session.handleAction (game stays ended)', () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: 'B+4.5' });
      renderPage();
      fireEvent.click(screen.getByText('留在棋盘'));
      expect(screen.queryByTestId('endgame-card')).toBeNull();
      expect(mockHandleAction).not.toHaveBeenCalled();
    });

    it('复盘本局 saves the LIVE sgf (no persisted user_games id is available at endgame), stashes it, and navigates to research', async () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: 'B+4.5' });
      const saveSGFSpy = vi.spyOn(API, 'saveSGF').mockResolvedValue({ sgf: '(;GM[1]FF[4]SZ[19])' });
      try {
        renderPage();
        fireEvent.click(screen.getByText('复盘本局'));
        expect(await screen.findByText('RESEARCH_PAGE')).toBeInTheDocument();
        expect(saveSGFSpy).toHaveBeenCalledWith('test-session');
        // Box-SSO guest mode (client-side zero-persistence, 4th layer): the handoff is
        // routed through the identity-scoped singleton, not raw sessionStorage directly.
        expect(getCurrentKioskActivityStorage().getItem('kioskReviewSgf')).toBe('(;GM[1]FF[4]SZ[19])');
        expect(sessionStorage.getItem('kioskReviewSgf')).toBeNull();
      } finally {
        saveSGFSpy.mockRestore();
      }
    });
  });

  describe('State D — 认输 error-red modal (B1.4)', () => {
    it('resign confirm button has color=error', () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      renderPage();
      fireEvent.click(screen.getByText('MOCK_RESIGN'));
      const confirmBtn = screen.getByRole('button', { name: '认输' });
      expect(confirmBtn.className).toMatch(/error/i);
    });

    // R2: the dialog staying open is still the contract, but the screen must never print the
    // raw exception text — it gets the classified copy instead (a bare Error has no `status`,
    // so requestFailureKind returns 'other' and failureLine renders the prefix alone).
    it('keeps the dialog open and reports a failed authoritative resign, without leaking the exception text', async () => {
      mockHandleAction.mockRejectedValueOnce(new Error('认输请求失败'));
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null, game_type: 'ai_ladder_ranked' });
      renderPage();
      fireEvent.click(screen.getByText('MOCK_RESIGN'));
      fireEvent.click(screen.getByRole('button', { name: '认输' }));
      expect(await screen.findByText('认输没成')).toBeInTheDocument();
      expect(screen.queryByText('认输请求失败')).toBeNull();
      expect(screen.getByRole('button', { name: '认输' })).toBeInTheDocument();
    });
  });

  describe('OGS online game authority', () => {
    const ogsPair: GameState['players_info'] = {
      B: { ...basePlayer, player_type: 'player:human', name: '对手' },
      W: { ...basePlayer, player_type: 'player:human', name: '我' },
    };
    const ogs = (over: Partial<GameState> = {}) => makeGameState({
      game_type: 'pvp_online', platform_my_color: 'W', players_info: ogsPair, ...over,
    });
    const route = '/kiosk/play/cross-platform/game/test-session';

    it('uses the authoritative OGS seat for move, count, resignation and return', async () => {
      mockGameState = ogs({ player_to_move: 'B' });
      const count = vi.spyOn(API, 'requestCount');
      try {
        renderPage(route);
        expect(capturedBoardProps.current?.playerColor).toBe('W');
        await act(async () => { await capturedBoardProps.current?.onMove?.(3, 3); });
        fireEvent.click(screen.getByText('MOCK_COUNT'));
        expect(mockOnMove).not.toHaveBeenCalled();
        expect(count).not.toHaveBeenCalled();
        expect(capturedControlPanelProps.current?.onTimeout).toBeUndefined();
        expect(capturedControlPanelProps.current?.onTimeExpired).toBeUndefined();
        fireEvent.click(screen.getByText('MOCK_RESIGN'));
        expect(screen.getByText('白方认输？')).toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: '认输' }));
        await waitFor(() => expect(mockHandleAction).toHaveBeenCalledWith('resign'));
        fireEvent.click(screen.getByText('退出对局'));
        fireEvent.click(screen.getByTestId('exit-leave-keep'));
        expect(await screen.findByText('OGS_HOME')).toBeInTheDocument();
      } finally { count.mockRestore(); }
    });

    it('sends only the OGS scoring decision and waits for the remote verdict', async () => {
      mockGameState = ogs({ platform_phase: 'scoring' });
      const score = vi.spyOn(API, 'platformOgsScoring').mockResolvedValue({ status: 'pending' });
      const localCount = vi.spyOn(API, 'requestCount');
      try {
        renderPage(route);
        fireEvent.click(screen.getByText('MOCK_OGS_ACCEPT'));
        expect(screen.getByText(/盒子尚未同步 OGS 死子标记/)).toBeInTheDocument();
        expect(score).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole('button', { name: '确认发送无死子' }));
        await waitFor(() => expect(score).toHaveBeenCalledWith('test-session', 'accept', 'mock-token'));
        expect(localCount).not.toHaveBeenCalled();
        expect(mockSetGameState).not.toHaveBeenCalled();
        expect(await screen.findByText(/等待 OGS/)).toBeInTheDocument();
      } finally { score.mockRestore(); localCount.mockRestore(); }
    });

    it('prevents duplicate OGS scoring sends while waiting for the platform', async () => {
      mockGameState = ogs({ platform_phase: 'scoring' });
      let resolveFirst!: (value: { status: 'pending' }) => void;
      const first = new Promise<{ status: 'pending' }>(resolve => { resolveFirst = resolve; });
      const score = vi.spyOn(API, 'platformOgsScoring').mockReturnValue(first);
      try {
        renderPage(route);
        fireEvent.click(screen.getByText('MOCK_OGS_ACCEPT'));
        fireEvent.click(screen.getByRole('button', { name: '确认发送无死子' }));
        fireEvent.click(screen.getByText('MOCK_OGS_ACCEPT'));
        expect(score).toHaveBeenCalledTimes(1);
        await act(async () => { resolveFirst({ status: 'pending' }); });
        // A confirmed send still waits for OGS; no local score or duplicate POST.
        fireEvent.click(screen.getByText('MOCK_OGS_ACCEPT'));
        expect(score).toHaveBeenCalledTimes(1);
      } finally { score.mockRestore(); }
    });

    it('can cancel the no-dead-stones confirmation without sending to OGS', () => {
      mockGameState = ogs({ platform_phase: 'scoring' });
      const score = vi.spyOn(API, 'platformOgsScoring');
      try {
        renderPage(route);
        fireEvent.click(screen.getByText('MOCK_OGS_ACCEPT'));
        fireEvent.click(screen.getByRole('button', { name: '取消无死子确认' }));
        expect(score).not.toHaveBeenCalled();
      } finally { score.mockRestore(); }
    });

    it('shows an OGS scoring failure and allows retry', async () => {
      mockGameState = ogs({ platform_phase: 'scoring' });
      const score = vi.spyOn(API, 'platformOgsScoring').mockRejectedValueOnce(new Error('network'))
        .mockResolvedValue({ status: 'pending' });
      try {
        renderPage(route);
        fireEvent.click(screen.getByText('MOCK_OGS_REJECT'));
        expect(await screen.findByText(/OGS 操作未送达/)).toBeInTheDocument();
        fireEvent.click(screen.getByText('MOCK_OGS_REJECT'));
        await waitFor(() => expect(score).toHaveBeenCalledTimes(2));
      } finally { score.mockRestore(); }
    });

    it.each([
      [new ApiError(409, 'conflict'), 'OGS 未确认这手棋'],
      [new ApiError(502, 'upstream'), 'OGS 暂时不可用'],
      [new Error('timeout'), '没有得到 OGS 确认'],
    ])('shows an online move failure instead of a silent console error', async (failure, expected) => {
      mockGameState = ogs({ player_to_move: 'W' });
      mockOnMove.mockRejectedValueOnce(failure);
      renderPage(route);
      await act(async () => { await capturedBoardProps.current?.onMove?.(3, 3); });
      expect(await screen.findByText(new RegExp(expected))).toBeInTheDocument();
      expect(mockSetGameState).not.toHaveBeenCalled();
    });
  });

  describe('本地对局 v2:两个出口 + 数子', () => {
    const human = { ...basePlayer, name: '' };
    const localPair: GameState['players_info'] = {
      B: { ...human, player_type: 'player:human' }, W: { ...human, player_type: 'player:human' },
    };
    const local = (over: Partial<GameState> = {}) =>
      makeGameState({ players_info: localPair, game_type: 'pvp_local', ...over });

    it('认输先问谁认输,按「白方认输」⇒ handleAction 带 color=W', async () => {
      mockGameState = local();
      renderPage();
      fireEvent.click(screen.getByText('MOCK_RESIGN'));
      expect(screen.getByText('哪一方认输？')).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '黑方认输' })).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: '白方认输' }));
      await waitFor(() => expect(mockHandleAction).toHaveBeenCalledWith('resign', { color: 'W' }));
    });

    it('认输框按「取消」⇒ 不发请求', () => {
      mockGameState = local();
      renderPage();
      fireEvent.click(screen.getByText('MOCK_RESIGN'));
      fireEvent.click(screen.getByRole('button', { name: '取消' }));
      expect(mockHandleAction).not.toHaveBeenCalled();
    });

    it('未终局退出 ⇒ 删会话、清活动会话、回对弈首页,绝不认输', async () => {
      mockGameState = local();
      const del = vi.spyOn(API, 'deleteSession').mockResolvedValue(undefined);
      try {
        renderPage();
        fireEvent.click(screen.getByText('退出对局'));
        expect(screen.getByText('退出这局？')).toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: '退出不保存' }));
        expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
        expect(del).toHaveBeenCalledWith('test-session');
        expect(clearActiveSession).toHaveBeenCalledWith('game');
        expect(mockHandleAction).not.toHaveBeenCalled();
      } finally { del.mockRestore(); }
    });

    it('确认弃局走删除会话，不走认输；删除失败时仍留在本局', async () => {
      mockGameState = local({ local_confirmation: { enabled: true, status: 'idle' } });
      const del = vi.spyOn(API, 'deleteSession').mockRejectedValueOnce(new ApiError(500, 'offline')).mockResolvedValue(undefined);
      try {
        renderPage();
        fireEvent.click(screen.getAllByRole('button', { name: '弃局' })[0]);
        expect(screen.getByRole('dialog')).toHaveTextContent('不会出现在复盘页面');
        fireEvent.click(screen.getByRole('button', { name: '确认弃局' }));
        expect(await screen.findByRole('alert')).toHaveTextContent('当前对局仍然保留');
        expect(screen.queryByText('PLAY_PAGE')).not.toBeInTheDocument();
        expect(clearActiveSession).not.toHaveBeenCalledWith('game');
        fireEvent.click(screen.getByRole('button', { name: '确认弃局' }));
        expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
        expect(del).toHaveBeenCalledTimes(2);
        expect(del).toHaveBeenCalledWith('test-session');
        expect(mockHandleAction).not.toHaveBeenCalledWith('resign', expect.anything());
      } finally { del.mockRestore(); }
    });

    // R1 ruling: 退出不保存 is pvp_local's ONLY exit, so a failed DELETE must not trap the
    // user either - stranding them cleans up nothing (the session is equally un-deleted
    // either way). The delete is still attempted best-effort; the user just isn't blocked
    // on it succeeding.
    it('删会话失败也照样离开(唯一出口不能被服务端调用挡住)', async () => {
      mockGameState = local();
      const del = vi.spyOn(API, 'deleteSession').mockRejectedValue(new ApiError(500, 'Request failed 500: boom'));
      try {
        renderPage();
        fireEvent.click(screen.getByText('退出对局'));
        fireEvent.click(screen.getByRole('button', { name: '退出不保存' }));
        expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
        expect(del).toHaveBeenCalledWith('test-session');
        expect(clearActiveSession).toHaveBeenCalledWith('game');
        expect(screen.queryByText('退出失败，请重试')).toBeNull();
      } finally { del.mockRestore(); }
    });

    it('已终局 ⇒ 直接离开,不弹框、不删会话', async () => {
      mockGameState = local({ end_result: 'W+R' });
      const del = vi.spyOn(API, 'deleteSession').mockResolvedValue(undefined);
      try {
        renderPage();
        fireEvent.click(screen.getByText('退出对局'));
        expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
        expect(del).not.toHaveBeenCalled();
      } finally { del.mockRestore(); }
    });

    it('手动数子失败按原因码说真话,不再一律「手数不足或已结束」', async () => {
      mockGameState = local();
      const rc = vi.spyOn(API, 'requestCount')
        .mockRejectedValue(new ApiError(400, 'x', { code: 'analysis_pending', message: 'x' }));
      try {
        renderPage();
        fireEvent.click(screen.getByText('MOCK_COUNT'));
        expect(await screen.findByText('还在算这一手的形势，稍等再数')).toBeInTheDocument();
      } finally { rc.mockRestore(); }
    });

    it('awaiting_count ⇒ 自动数子,屏上说「正在数子…」', async () => {
      // 后端真实行为(core/game.py):双 pass 后 end_result 一定非空(终局提示语或人工比分),
      // 同时带 awaiting_count=true;数子判据是「有没有 awaiting_count」,不是「有没有 end_result」——
      // fixture 照后端的形状写,否则这条测试对 F1 那个 bug 免疫(改之前也是绿的)。
      mockGameState = local({ awaiting_count: true, end_result: '终局' });
      const rc = vi.spyOn(API, 'requestCount').mockReturnValue(new Promise(() => {}));
      try {
        renderPage();
        expect(await screen.findByText('正在数子…')).toBeInTheDocument();
        expect(rc).toHaveBeenCalledWith('test-session');
      } finally { rc.mockRestore(); }
    });

    it('本地对局不因页面默认开关自动请求分析，数子由自身操作授权', () => {
      mockGameState = local();
      const an = vi.spyOn(API, 'analyzeCurrent').mockResolvedValue({} as never);
      try {
        renderPage();
        expect(an).not.toHaveBeenCalled();
      } finally { an.mockRestore(); }
    });

    it('非本地对局的认输框逐字不变:确认后 handleAction 只带 action', async () => {
      mockGameState = makeGameState({ players_info: localPair, game_type: 'free' });
      renderPage();
      fireEvent.click(screen.getByText('MOCK_RESIGN'));
      fireEvent.click(screen.getByRole('button', { name: '认输' }));
      await waitFor(() => expect(mockHandleAction).toHaveBeenCalledWith('resign'));
    });
  });

  describe('超时判负 (S3-5)', () => {
    const human = { ...basePlayer, name: '' };
    const localPair: GameState['players_info'] = {
      B: { ...human, player_type: 'player:human' }, W: { ...human, player_type: 'player:human' },
    };
    const local = (over: Partial<GameState> = {}) =>
      makeGameState({ players_info: localPair, game_type: 'pvp_local', ...over });

    it('到点 ⇒ 调一次 API.timeout,成功用返回的 state', async () => {
      mockGameState = local();
      const newState = local({ current_node_id: 9 });
      const to = vi.spyOn(API, 'timeout').mockResolvedValue({ session_id: 'test-session', state: newState });
      try {
        renderPage();
        fireEvent.click(screen.getByText('MOCK_TIMEOUT'));
        await waitFor(() => expect(to).toHaveBeenCalledWith('test-session'));
        await waitFor(() => expect(mockSetGameState).toHaveBeenCalledWith(newState));
      } finally { to.mockRestore(); }
    });

    it('409 time_not_expired ⇒ 用附带的最新 state 重算,不弹错误', async () => {
      mockGameState = local();
      const newState = local({ current_node_id: 9 });
      const to = vi.spyOn(API, 'timeout')
        .mockRejectedValue(new ApiError(409, 'x', { code: 'time_not_expired', state: newState }));
      try {
        renderPage();
        fireEvent.click(screen.getByText('MOCK_TIMEOUT'));
        await waitFor(() => expect(mockSetGameState).toHaveBeenCalledWith(newState));
        expect(screen.queryByText('超时判定没有完成')).toBeNull();
      } finally { to.mockRestore(); }
    });

    it('非 409 错误 ⇒ 说「超时判定没有完成」,不崩', async () => {
      mockGameState = local();
      const to = vi.spyOn(API, 'timeout').mockRejectedValue(new Error('network down'));
      try {
        renderPage();
        fireEvent.click(screen.getByText('MOCK_TIMEOUT'));
        expect(await screen.findByText('超时判定没有完成')).toBeInTheDocument();
      } finally { to.mockRestore(); }
    });

    it('终局且 end_result 以 +T 结尾 ⇒ 右栏状态条写明谁超时负、谁胜、第几手,并有复盘本局键', () => {
      mockGameState = local({ end_result: 'W+T', current_node_index: 130 });
      renderPage();
      const bar = screen.getByTestId('auto-count-status');
      expect(bar).toHaveTextContent('黑方超时负');
      expect(bar).toHaveTextContent('白超时胜');
      expect(bar).toHaveTextContent('第 131 手');
      expect(bar).toHaveTextContent('已存进历史对局');
      expect(within(bar).getByRole('button', { name: '复盘本局' })).toBeInTheDocument();
      // 超时判负那一态由右栏状态条说完 —— 居中的终局卡不再重复一遍(见 GamePage.tsx 注释)。
      expect(screen.queryByTestId('endgame-card')).toBeNull();
    });

    it('超时终局到达时关闭此前打开的退出确认框', async () => {
      mockGameState = local();
      const { rerender } = renderPage();
      fireEvent.click(screen.getByText('退出对局'));
      expect(screen.getByText('继续下')).toBeInTheDocument();

      mockGameState = local({ end_result: 'W+T' });
      rerender(pageTree());

      await waitFor(() => {
        expect(screen.queryByText('继续下')).toBeNull();
        expect(screen.queryByText('退出不保存')).toBeNull();
      });
    });

    it('非 pvp_local 局不传 onTimeExpired', () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      renderPage();
      expect(capturedControlPanelProps.current?.onTimeExpired).toBeUndefined();
    });
  });

  // --- 3D board removed from kiosk (2026-07-13) -------------------------------------
  describe('self-owned lobby room', () => {
    it('renders the real four-action lobby panel and privately requests territory on click', async () => {
      mockGameState = makeGameState({ game_type: 'pvp_lobby', platform_my_color: 'B',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '我' },
          W: { ...basePlayer, player_type: 'player:human', name: '对手' } } });
      const territory = vi.spyOn(API, 'lobbyTerritory').mockResolvedValue({ session_id: 'test-session', game_id: 'test-game',
        current_node_id: 5, move_count: 5, board_size: [19, 19], ownership: Array(361).fill(.5),
        black_area: 80, white_area: 70, stale: false });
      try {
        renderPage('/kiosk/play/pvp/room/test-session');
        expect(screen.getByRole('heading', { name: '大厅对局' })).toBeInTheDocument();
        expect(territory).not.toHaveBeenCalled();
        fireEvent.click(screen.getByRole('button', { name: '领地' }));
        await waitFor(() => expect(territory).toHaveBeenCalledWith('test-session', 'mock-token'));
        await waitFor(() => expect(capturedBoardProps.current?.engineOverlay).toEqual(expect.objectContaining({ kind: 'area' })));
        expect(mockSetGameState).not.toHaveBeenCalled();
      } finally { territory.mockRestore(); }
    });

    it('holds moves and resignation while automatic count is pending', async () => {
      mockGameState = makeGameState({ game_type: 'pvp_lobby', platform_my_color: 'W', player_to_move: 'W',
        end_result: '终局', awaiting_count: true, degraded: false,
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' } } });
      renderPage('/kiosk/play/pvp/room/test-session');
      expect(screen.getByText('正在自动数子')).toBeInTheDocument();
      await act(async () => { await capturedBoardProps.current?.onMove?.(3, 3); });
      expect(mockOnMove).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole('button', { name: '认输' }));
      expect(screen.queryByText('确认认输？')).not.toBeInTheDocument();
    });
    it('applies a central opponent departure result carried by game_end', () => {
      mockGameState = makeGameState({ game_type: 'pvp_lobby', platform_my_color: 'W',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' } } });
      const { rerender } = renderPage('/kiosk/play/pvp/room/test-session');
      mockGameEndData = { reason: 'forfeit', result: 'W+R' };
      rerender(pageTree('/kiosk/play/pvp/room/test-session'));
      expect(mockSetGameState).toHaveBeenCalledWith(expect.any(Function));
      mockGameState = mockSetGameState.mock.lastCall![0](mockGameState);
      rerender(pageTree('/kiosk/play/pvp/room/test-session'));
      expect(screen.getByTestId('result-badge')).toBeInTheDocument();
    });
    it('uses central identity to offer the opponent count request and responds', async () => {
      strictBox.value = true;
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ user_id: 42 }), { status: 200 })));
      mockGameState = makeGameState({ game_type: 'pvp_lobby', platform_my_color: 'W',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' } } });
      const respond = vi.spyOn(API, 'respondCount').mockResolvedValue({ accepted: true });
      try {
        renderPage('/kiosk/play/pvp/room/test-session');
        await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/pvp/identity', expect.anything()));
        act(() => capturedSessionOptions.current?.onCountRequest?.({ requester_id: 42, requester_name: '我' }));
        expect(screen.queryByRole('button', { name: '接受数子' })).not.toBeInTheDocument();
        act(() => capturedSessionOptions.current?.onCountRequest?.({ requester_id: 1, requester_name: '对手' }));
        expect(screen.getByRole('dialog')).toHaveTextContent('对手');
        expect(screen.getByRole('button', { name: '拒绝数子' })).toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: '接受数子' }));
        await waitFor(() => expect(respond).toHaveBeenCalledWith('test-session', true, 'mock-token'));
      } finally { respond.mockRestore(); vi.unstubAllGlobals(); }
    });

    it('translates the same open count invitation and retained rejection notice without resending', async () => {
      const requesterName = "停一手 A$&B $` $' $$";
      let locale = 'en';
      const messages: Record<string, Record<string, string>> = {
        en: { 'game:opponent_count_title': 'Opponent requests scoring', 'game:opponent_count_body': '{name} asks to end and score. Accept?', 'game:count_request_rejected': 'Scoring request declined' },
        ko: { 'game:opponent_count_title': '상대의 계가 요청', 'game:opponent_count_body': '{name} 님이 종료와 계가를 요청합니다. 수락할까요?', 'game:count_request_rejected': '계가 요청이 거절되었습니다' },
      };
      const translate = vi.spyOn(i18n, 't').mockImplementation((key, fallback) => messages[locale][key] ?? fallback ?? key);
      const respond = vi.spyOn(API, 'respondCount');
      try {
        mockGameState = makeGameState({ game_type: 'pvp_lobby', platform_my_color: 'W',
          players_info: { B: { ...basePlayer, player_type: 'player:human', name: 'Opponent' }, W: { ...basePlayer, player_type: 'player:human', name: 'Me' } } });
        const view = renderPage('/kiosk/play/pvp/room/test-session');
        act(() => capturedSessionOptions.current?.onCountRequest?.({ requester_id: 2, requester_name: requesterName }));
        expect(screen.getByRole('dialog')).toHaveTextContent('Opponent requests scoring');
        expect(screen.getByRole('dialog')).toHaveTextContent(`${requesterName} asks to end and score. Accept?`);
        locale = 'ko'; view.rerender(pageTree('/kiosk/play/pvp/room/test-session'));
        expect(screen.getByRole('dialog')).toHaveTextContent('상대의 계가 요청');
        expect(screen.getByRole('dialog')).toHaveTextContent(`${requesterName} 님이`);
        act(() => capturedSessionOptions.current?.onCountRejected?.());
        expect(screen.getByTestId('lobby-count-notice')).toHaveTextContent('계가 요청이 거절되었습니다');
        locale = 'en'; view.rerender(pageTree('/kiosk/play/pvp/room/test-session'));
        expect(screen.getByTestId('lobby-count-notice')).toHaveTextContent('Scoring request declined');
        expect(respond).not.toHaveBeenCalled();
      } finally { translate.mockRestore(); respond.mockRestore(); }
    });

    it('can reject an opponent count request' , async () => {
      mockGameState = makeGameState({ game_type: 'pvp_lobby', platform_my_color: 'W',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' } } });
      const respond = vi.spyOn(API, 'respondCount').mockResolvedValue({ accepted: false });
      try {
        renderPage('/kiosk/play/pvp/room/test-session');
        act(() => capturedSessionOptions.current?.onCountRequest?.({ requester_id: 2, requester_name: '对手' }));
        fireEvent.click(screen.getByRole('button', { name: '拒绝数子' }));
        await waitFor(() => expect(respond).toHaveBeenCalledWith('test-session', false, 'mock-token'));
      } finally { respond.mockRestore(); }
    });

    it('shows pending count and clears it on rejection or timeout', async () => {
      mockGameState = makeGameState({ history: Array(100).fill({}), game_type: 'pvp_lobby', platform_my_color: 'W',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' } } });
      const request = vi.spyOn(API, 'requestCount').mockResolvedValue({ status: 'pending' });
      try {
        renderPage('/kiosk/play/pvp/room/test-session');
        fireEvent.click(screen.getByRole('button', { name: '数子' }));
        expect(await screen.findByText('等待对方确认数子')).toBeInTheDocument();
        act(() => capturedSessionOptions.current?.onCountRejected?.());
        expect(screen.getByText('数子请求已被拒绝')).toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: '数子' }));
        expect(await screen.findByText('等待对方确认数子')).toBeInTheDocument();
        act(() => capturedSessionOptions.current?.onCountTimeout?.());
        expect(screen.getByText('数子请求已超时')).toBeInTheDocument();
      } finally { request.mockRestore(); }
    });

    it('does not classify a count invitation when central identity fails', async () => {
      strictBox.value = true;
      const identityFetch = vi.fn().mockResolvedValueOnce(new Response('{}', { status: 503 }))
        .mockResolvedValueOnce(new Response(JSON.stringify({ user_id: 42 }), { status: 200 }));
      vi.stubGlobal('fetch', vi.fn((url: string) => url === '/api/pvp/identity' ? identityFetch()
        : Promise.resolve(new Response('[]', { status: 200 }))));
      mockGameState = makeGameState({ game_type: 'pvp_lobby', platform_my_color: 'W',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' } } });
      try {
        renderPage('/kiosk/play/pvp/room/test-session');
        act(() => capturedSessionOptions.current?.onCountRequest?.({ requester_id: 1, requester_name: '对手' }));
        expect(await screen.findByText('无法确认中央账号身份，暂不能处理数子请求')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: '接受数子' })).not.toBeInTheDocument();
        fireEvent.click(screen.getByRole('button', { name: '重试身份' }));
        expect(await screen.findByRole('button', { name: '接受数子' })).toBeInTheDocument();
      } finally { vi.unstubAllGlobals(); }
    });
    it('blocks a stale board on central outage and offers a real reconnect', async () => {
      mockGameState = makeGameState({ game_type: 'pvp_lobby', platform_my_color: 'W',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' } } });
      mockConnectionLost = 'central';
      renderPage('/kiosk/play/pvp/room/test-session');
      expect(capturedSessionOptions.current?.centralRoom).toBe(true);
      expect(screen.getByTestId('central-room-disconnected')).toHaveTextContent('中央连接中断');
      expect(screen.queryByTestId('board')).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: '重新连接' }));
      expect(mockReconnect).toHaveBeenCalledOnce();
    });
    it('keeps return-to-game state when the first room load gets a transient 503', () => {
      mockGameState = undefined;
      mockConnectionLost = 'central';
      mockSessionError = 'Failed to get state';
      renderPage('/kiosk/play/pvp/room/test-session');
      expect(screen.getByTestId('central-room-disconnected')).toBeInTheDocument();
      expect(clearActiveSession).not.toHaveBeenCalled();
    });
    it('uses the central seat to block opponent moves and returns to the lobby', async () => {
      mockGameState = makeGameState({
        game_type: 'pvp_lobby', platform_my_color: 'W', player_to_move: 'B',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' }, W: { ...basePlayer, player_type: 'player:human', name: '我' } },
      });
      renderPage('/kiosk/play/pvp/room/test-session');
      expect(capturedBoardProps.current?.playerColor).toBe('W');
      await act(async () => { await capturedBoardProps.current?.onMove?.(3, 3); });
      expect(mockOnMove).not.toHaveBeenCalled();
      fireEvent.click(screen.getByText('退出对局'));
      fireEvent.click(screen.getByTestId('exit-leave-keep'));
      expect(await screen.findByText('PVP_LOBBY')).toBeInTheDocument();
    });
    it('retries central counting after a degraded two-pass result without replaying moves', async () => {
      mockGameState = makeGameState({
        game_type: 'pvp_lobby', platform_my_color: 'W', player_to_move: 'W',
        degraded: true, awaiting_count: true, end_result: 'board-game-end',
        players_info: { B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' } },
      });
      const count = vi.spyOn(API, 'requestCount').mockResolvedValue({ state: mockGameState } as never);
      try {
        renderPage('/kiosk/play/pvp/room/test-session');
        expect(screen.getByTestId('lobby-count-error')).toHaveTextContent('自动数子失败');
        await act(async () => { await capturedBoardProps.current?.onMove?.(3, 3); });
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: '停一手' })); });
        expect(mockOnMove).not.toHaveBeenCalled();
        expect(mockHandleAction).not.toHaveBeenCalledWith('pass');
        fireEvent.click(screen.getByRole('button', { name: '重试数子' }));
        await waitFor(() => expect(count).toHaveBeenCalledWith('test-session', 'mock-token'));
      } finally { count.mockRestore(); }
    });
  });
  // The 3D Go board was dropped to free ~321MB of Mali GPU memory contending with KataGo's
  // OpenCL on the RK3562. Guard against reintroduction: only the 2D Board ever renders.
  describe('3D board removed', () => {
    it.each(['free', 'ranked', 'rated', 'ai_ladder_ranked', 'pvp_local', 'pvp_online'] as const)(
      'uses the visible canvas as the %s move-sound paint barrier', (game_type) => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null, current_node_id: 37, game_type });
      renderPage();

      expect(capturedSessionOptions.current?.deferMoveSoundUntilPaint).toBe(true);
      act(() => capturedBoardProps.current?.onPaintedNode?.(37));
      expect(mockAcknowledgePaintedNode).toHaveBeenCalledWith(37);
    });

    it('renders only the 2D Board and never a 3D board', () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      renderPage();
      expect(screen.getByTestId('board')).toBeInTheDocument();
      expect(screen.queryByTestId('board3d')).toBeNull();
    });
  });

  describe('unconditional exit guarantees (Tasks E1-E4)', () => {
    it('Task E1: CaptureGuide yields to showExitConfirm, restores on cancel, yields to sessionGone, and allows leaving without resigning', async () => {
      mockIsVisionEnabled = true;
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      mockSyncEvents = [{ seq: 1, type: 'capture_pending', data: { positions: [[7, 7, 2]] } }];
      const { rerender } = renderPage();

      const captureDialog = await screen.findByRole('dialog', { name: '请提走棋子' });
      fireEvent.click(within(captureDialog).getByRole('button', { name: '退出对局' }));
      const exitDialog = await screen.findByRole('dialog', { name: /认输并退出/ });
      expect(screen.queryByRole('dialog', { name: '请提走棋子' })).toBeNull();

      fireEvent.click(within(exitDialog).getByRole('button', { name: '取消' }));
      expect(await screen.findByRole('dialog', { name: '请提走棋子' })).toBeInTheDocument();

      mockConnectionLost = 'gone';
      rerender(pageTree());
      expect(screen.queryByRole('dialog', { name: '请提走棋子' })).toBeNull();
      expect(screen.getByTestId('game-gone-leave')).toBeEnabled();

      mockConnectionLost = null;
      rerender(pageTree());
      const restored = await screen.findByRole('dialog', { name: '请提走棋子' });
      fireEvent.click(within(restored).getByRole('button', { name: '退出对局' }));
      fireEvent.click(await screen.findByTestId('exit-leave-keep'));
      expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
    });

    it('Task E1: PhysicalSyncEscalationDialog exposes Exit Game and yields to showExitConfirm and sessionGone', async () => {
      mockIsVisionEnabled = true;
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      mockPhysicalReminder = { kind: 'escalation', to_place: [[3, 3]], to_remove: [] };
      const { rerender } = renderPage();

      const escalation = await screen.findByRole('dialog', { name: '物理棋盘长时间未跟上对局' });
      fireEvent.click(within(escalation).getByRole('button', { name: '退出对局' }));
      expect(await screen.findByRole('dialog', { name: /认输并退出/ })).toBeInTheDocument();
      expect(screen.queryByRole('dialog', { name: '物理棋盘长时间未跟上对局' })).toBeNull();

      fireEvent.click(screen.getByRole('button', { name: '取消' }));
      expect(await screen.findByRole('dialog', { name: '物理棋盘长时间未跟上对局' })).toBeInTheDocument();

      mockConnectionLost = 'gone';
      rerender(pageTree());
      expect(screen.queryByRole('dialog', { name: '物理棋盘长时间未跟上对局' })).toBeNull();
      expect(screen.getByTestId('game-gone-leave')).toBeEnabled();
    });

    it('Task E2: EngineMoveErrorDialog exposes Exit Game in error and waiting phases, suppresses under showExitConfirm, and exits even if resign rejects', async () => {
      mockIsVisionEnabled = true;
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      mockPhysicalEngineError = { col: 3, row: 3, attempts: 3, detail: 'genmove timeout', recovery_token: 'tok-e2' };
      const cancelSpy = vi.spyOn(API, 'visionEngineMoveCancel').mockResolvedValue({ ok: true, awaiting_removal: true });
      mockHandleAction.mockRejectedValueOnce(new Error('resign down'));
      try {
        renderPage();
        const errDialog = await screen.findByRole('dialog', { name: '星阵连接出错' });
        fireEvent.click(within(errDialog).getByRole('button', { name: '拿回棋子' }));
        const waitDialog = await screen.findByRole('dialog', { name: '等待拿回棋子' });

        fireEvent.click(within(waitDialog).getByRole('button', { name: '退出对局' }));
        const exitDialog = await screen.findByRole('dialog', { name: /认输并退出/ });
        expect(screen.queryByRole('dialog', { name: '等待拿回棋子' })).toBeNull();

        // Cancel restores waiting phase intact
        fireEvent.click(within(exitDialog).getByRole('button', { name: '取消' }));
        const waitAgain = await screen.findByRole('dialog', { name: '等待拿回棋子' });

        // Exit again, resign fails, leave without resigning still succeeds
        fireEvent.click(within(waitAgain).getByRole('button', { name: '退出对局' }));
        const exitAgain = await screen.findByRole('dialog', { name: /认输并退出/ });
        fireEvent.click(within(exitAgain).getByRole('button', { name: '认输并退出' }));
        expect(await within(exitAgain).findByText('认输没成')).toBeInTheDocument();
        fireEvent.click(within(exitAgain).getByRole('button', { name: '先离开，不认输' }));
        expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
      } finally {
        cancelSpy.mockRestore();
      }
    });

    it('Task E2: opponentCountRequest exposes Exit Game when respondCount rejects and exits to pvp lobby', async () => {
      mockGameState = makeGameState({
        game_type: 'pvp_lobby',
        platform_my_color: 'W',
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' },
        },
      });
      const respond = vi.spyOn(API, 'respondCount').mockRejectedValueOnce(new Error('network fail'));
      try {
        renderPage('/kiosk/play/pvp/room/test-session');
        act(() => capturedSessionOptions.current?.onCountRequest?.({ requester_id: 2, requester_name: '对手' }));
        const countDialog = await screen.findByRole('dialog', { name: '对方请求数子' });
        fireEvent.click(within(countDialog).getByRole('button', { name: '拒绝数子' }));
        expect(await within(countDialog).findByRole('alert')).toBeInTheDocument();

        fireEvent.click(within(countDialog).getByRole('button', { name: '退出对局' }));
        expect(screen.queryByRole('dialog', { name: '对方请求数子' })).toBeNull();
        fireEvent.click(await screen.findByTestId('exit-leave-keep'));
        expect(await screen.findByText('PVP_LOBBY')).toBeInTheDocument();
      } finally {
        respond.mockRestore();
      }
    });

    it('Task E2: showResignConfirm renders inline resignError with leave-without-resigning fallback and clears on game over', async () => {
      mockGameState = makeGameState({
        game_type: 'pvp_online',
        platform_my_color: 'W',
        platform_phase: 'scoring',
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '对手' },
          W: { ...basePlayer, player_type: 'player:human', name: '我' },
        },
      });
      mockHandleAction.mockRejectedValueOnce(new Error('ogs down'));
      const { rerender } = renderPage('/kiosk/play/cross-platform/game/test-session');

      fireEvent.click(screen.getByText('MOCK_RESIGN'));
      const resignDialog = await screen.findByRole('dialog', { name: '白方认输？' });
      fireEvent.click(within(resignDialog).getByRole('button', { name: '认输' }));
      expect(await within(resignDialog).findByRole('alert')).toHaveTextContent('认输没成');
      expect(within(resignDialog).getByRole('button', { name: '先离开，不认输' })).toBeEnabled();

      // Open OGS no-dead confirm, then end game -> both dialogs auto-close
      fireEvent.click(within(resignDialog).getByRole('button', { name: '取消' }));
      fireEvent.click(screen.getByText('MOCK_OGS_ACCEPT'));
      expect(await screen.findByText('确认无死子')).toBeInTheDocument();
      mockGameState = { ...mockGameState, end_result: 'W+R' };
      rerender(pageTree('/kiosk/play/cross-platform/game/test-session'));
      await waitFor(() => {
        expect(screen.queryByText('确认无死子')).toBeNull();
        expect(screen.queryByRole('dialog', { name: '白方认输？' })).toBeNull();
      });
    });

    it('Task E3: pvp_local Exit Game works during recognizing + dropped connection and post-game dropped toast is suppressed while EndgameCard supports onClose', async () => {
      const topbar = document.createElement('div');
      topbar.id = 'kiosk-topbar-actions';
      document.body.appendChild(topbar);
      const delSpy = vi.spyOn(API, 'deleteSession').mockResolvedValue(undefined);
      try {
        mockGameState = makeGameState({
          game_type: 'pvp_local',
          local_confirmation: { enabled: true, status: 'recognizing' },
          players_info: {
            B: { ...basePlayer, player_type: 'player:human', name: '黑' },
            W: { ...basePlayer, player_type: 'player:human', name: '白' },
          },
        });
        mockConnectionLost = 'dropped';
        renderPage('/kiosk/play/pvp/local/game/test-session');
        const exitBtn = within(topbar).getByRole('button', { name: '退出对局' });
        expect(exitBtn).toBeEnabled();
        fireEvent.click(exitBtn);
        const exitConfirm = await screen.findByRole('dialog', { name: '退出这局？' });
        fireEvent.click(within(exitConfirm).getByRole('button', { name: '退出不保存' }));
        expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
      } finally {
        delSpy.mockRestore();
        topbar.remove();
      }

      // Post-game dropped toast suppressed and EndgameCard closes on Escape
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: 'B+4.5' });
      mockConnectionLost = 'dropped';
      renderPage();
      expect(screen.queryByText(/实时连接断了/)).toBeNull();
      const card = screen.getByTestId('endgame-card');
      fireEvent.keyDown(card, { key: 'Escape', code: 'Escape' });
      await waitFor(() => expect(screen.queryByTestId('endgame-card')).toBeNull());
    });

    it('Task E4: showExitConfirm guards only resign-and-exit while pending, keeping leave-without-resigning and cancel immediately clickable', async () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      mockHandleAction.mockImplementationOnce(() => new Promise(() => {}));
      renderPage();
      fireEvent.click(screen.getByText('退出对局'));
      const exitDialog = await screen.findByRole('dialog', { name: /认输并退出/ });
      const resignExitBtn = within(exitDialog).getByRole('button', { name: '认输并退出' });
      const leaveKeepBtn = within(exitDialog).getByTestId('exit-leave-keep');
      const cancelBtn = within(exitDialog).getByRole('button', { name: '取消' });

      fireEvent.click(resignExitBtn);
      await waitFor(() => expect(resignExitBtn).toBeDisabled());
      expect(leaveKeepBtn).toBeEnabled();
      expect(cancelBtn).toBeEnabled();

      fireEvent.click(leaveKeepBtn);
      expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
    });

    it('localGame showResignConfirm guards side resign buttons while pending, shows inline resignError, and keeps cancel and leave enabled', async () => {
      let rejectResign!: (err: Error) => void;
      mockHandleAction.mockImplementationOnce(() => new Promise((_res, rej) => { rejectResign = rej; }));
      mockGameState = makeGameState({
        game_type: 'pvp_local',
        players_info: {
          B: { ...basePlayer, player_type: 'player:human', name: '黑' },
          W: { ...basePlayer, player_type: 'player:human', name: '白' },
        },
      });
      renderPage();
      fireEvent.click(screen.getByText('MOCK_RESIGN'));
      const dialog = await screen.findByRole('dialog', { name: '哪一方认输？' });
      const blackBtn = within(dialog).getByRole('button', { name: '黑方认输' });
      const whiteBtn = within(dialog).getByRole('button', { name: '白方认输' });
      const cancelBtn = within(dialog).getByRole('button', { name: '取消' });
      const leaveBtn = within(dialog).getByRole('button', { name: '先离开，不认输' });

      fireEvent.click(blackBtn);
      await waitFor(() => {
        expect(blackBtn).toBeDisabled();
        expect(whiteBtn).toBeDisabled();
      });
      expect(cancelBtn).toBeEnabled();
      expect(leaveBtn).toBeEnabled();

      await act(async () => { rejectResign(new Error('network fail')); });
      expect(await within(dialog).findByRole('alert')).toHaveTextContent('认输没成');
      expect(blackBtn).toBeEnabled();
      expect(whiteBtn).toBeEnabled();
      fireEvent.click(leaveBtn);
      expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
    });

    it('clears resignError when closing showExitConfirm via 取消', async () => {
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      mockHandleAction.mockRejectedValueOnce(new Error('resign down'));
      renderPage();
      fireEvent.click(screen.getByText('退出对局'));
      const exitDialog = await screen.findByRole('dialog', { name: /认输并退出/ });
      fireEvent.click(within(exitDialog).getByRole('button', { name: '认输并退出' }));
      expect(await within(exitDialog).findByRole('alert')).toHaveTextContent('认输没成');

      fireEvent.click(within(exitDialog).getByRole('button', { name: '取消' }));
      await waitFor(() => expect(screen.queryByRole('dialog', { name: /认输并退出/ })).toBeNull());
      // Must NOT flash a lingering Snackbar alert after cancelling showExitConfirm
      expect(screen.queryByRole('alert')).toBeNull();
    });

    it('Task E5: BoardMismatchDialog backdrop click, Escape, and Exit Game open showExitConfirm even while recovery check is pending, and cancel restores mismatch dialog', async () => {
      mockIsVisionEnabled = true;
      mockGameState = makeGameState({ players_info: aiVsHuman, end_result: null });
      mockSyncEvents = [{ seq: 1, type: 'illegal_change', data: { positions: [[15, 15, 1]], missing: [] } }];
      const verifySpy = vi.spyOn(API, 'visionVerifySync').mockReturnValueOnce(new Promise(() => {}));
      try {
        const { baseElement } = renderPage();
        const mismatch = await screen.findByRole('dialog', { name: '盘面与对局不一致' });

        // Put BoardMismatchDialog into pending === true
        fireEvent.click(within(mismatch).getByRole('button', { name: '已按提示调整' }));
        expect(await within(mismatch).findByRole('button', { name: '正在核对盘面…' })).toBeDisabled();

        // Backdrop click must open showExitConfirm instead of trapping taps
        const backdrop = baseElement.querySelector('.kiosk-game-side-dialog .MuiDialog-container')!;
        fireEvent.mouseDown(backdrop);
        fireEvent.click(backdrop);
        const exitFromBackdrop = await screen.findByRole('dialog', { name: /认输并退出/ });
        expect(screen.queryByRole('dialog', { name: '盘面与对局不一致' })).toBeNull();

        // Cancel restores mismatch dialog cleanly
        fireEvent.click(within(exitFromBackdrop).getByRole('button', { name: '取消' }));
        const restored = await screen.findByRole('dialog', { name: '盘面与对局不一致' });

        // Escape key also opens showExitConfirm
        fireEvent.keyDown(restored, { key: 'Escape', code: 'Escape' });
        const exitFromEsc = await screen.findByRole('dialog', { name: /认输并退出/ });
        fireEvent.click(within(exitFromEsc).getByRole('button', { name: '取消' }));
        const restoredAgain = await screen.findByRole('dialog', { name: '盘面与对局不一致' });

        // Always-enabled Exit Game button opens showExitConfirm and lets user leave
        const exitBtn = within(restoredAgain).getByRole('button', { name: '退出对局' });
        expect(exitBtn).toBeEnabled();
        fireEvent.click(exitBtn);
        fireEvent.click(await screen.findByTestId('exit-leave-keep'));
        expect(await screen.findByText('PLAY_PAGE')).toBeInTheDocument();
      } finally {
        verifySpy.mockRestore();
      }
    });
  });
});
