import { drawStoneSprite, loadBoardImages, stoneImage } from './board/boardUtils';
import { useKioskCanvasDigits } from '../kiosk/typography/useKioskCanvasDigits';
import { getBoardStylePalette, useBoardAppearance } from './board/stoneAppearance';
import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { type GameState, type HintMove } from '../api';
import { useTranslation } from '../hooks/useTranslation';
import { resolveBoardIntersectionAction } from './boardInteraction';
import type { RankedCandidatePoint } from '../features/analysis/kioskCandidates';
import { drawRankedCandidate } from './board/drawRankedCandidate';

// Top-3 AI hint candidate palette — synchronized with physical board LEDs & HintPanel:
// 1st choice (首选): Red, 2nd choice (次选): Yellow, 3rd choice (三选): Green.
export const HINT_CANDIDATE_PALETTE = [
  {
    fill0: 'rgba(255, 92, 92, 0.96)',
    fill1: 'rgba(235, 52, 52, 0.94)',
    stroke: 'rgba(255, 255, 255, 0.92)',
    textMain: 'rgba(255, 255, 255, 0.98)',
    textSub: 'rgba(255, 255, 255, 0.90)',
  },
  {
    fill0: 'rgba(255, 224, 71, 0.96)',
    fill1: 'rgba(234, 179, 8, 0.94)',
    stroke: 'rgba(255, 255, 255, 0.90)',
    textMain: 'rgba(16, 20, 18, 0.96)',
    textSub: 'rgba(16, 20, 18, 0.86)',
  },
  {
    fill0: 'rgba(74, 222, 128, 0.96)',
    fill1: 'rgba(34, 197, 94, 0.94)',
    stroke: 'rgba(255, 255, 255, 0.90)',
    textMain: 'rgba(12, 19, 15, 0.96)',
    textSub: 'rgba(12, 19, 15, 0.86)',
  },
] as const;

// Golaxy-engine analysis overlay (kiosk engineMode: 领地/支招/变化图). Optional and
// additive — when absent, rendering is byte-for-byte identical to before this prop existed.
// Coords are in the SAME (col,row) space as gameState.stones (no flip) — see Board.tsx
// gridToCanvas usage below and task-13-4-brief.md's coordinate-alignment note.
export type EngineOverlay =
  | { kind: 'area'; ownership: { col: number; row: number; value: number }[] }
  | { kind: 'judge'; ownership: { col: number; row: number; owner: string }[] }
  | { kind: 'options'; candidates: { col: number; row: number; prob: number; winrate: number; delta: number }[] }
  | { kind: 'variation'; sequence: { col: number; row: number }[] };

export interface BoardProps {
  gameState: GameState;
  onMove: (x: number, y: number) => void;
  onNavigate?: (nodeId: number) => void;
  analysisToggles: Record<string, boolean>;
  boardSize?: number;
  stones?: GameState['stones'];
  width?: number;
  height?: number;
  playerColor?: 'B' | 'W' | null;
  engineOverlay?: EngineOverlay | null;
  /** Top-N AI hint candidates (free play 支招), synchronized with physical Red/Yellow/Green LEDs. */
  hintMoves?: HintMove[] | null;
  rankedCandidates?: RankedCandidatePoint[] | null;
  /**
   * 「刻度带在外面」模式 —— kiosk 布局 A 的 `.kiosk-board` 自己有四条 28px 刻度带,
   * 盘只负责 460×460 的落子区。默认 `false`,galaxy / ZenMode / 复盘一个字节都不变。
   *
   * 打开之后**三件事一起变,少一件就白改**(它们共同保证「刻度带的字心 = 盘上那条线」):
   *   ① 留白 1.5 格 → **0.5 格**。共享外壳规范 §8 `:432` 要交叉点棋盘取 0.5:
   *      外面 N 个字**均分**在 460 上、第 i 个字心落在 `(i+0.5)/N`,盘上第 i 条线在
   *      `(0.5+i)/N` —— **两式相等当且仅当 margin = 0.5**。1.5 的盘配 0.5 的带,
   *      字和线整整错开一格(≈24px)。
   *   ② 容器 `padding: 4px` + `min(w,h) − 8` → **0**。落子区多大画布就多大,
   *      否则线整体内缩 4px,而外面的字不缩。
   *   ③ 格距 `Math.floor(...)` → **不取整**。460/19 = 24.21;取整成 24 之后盘只有 456,
   *      两侧各偏 2px —— 一眼看不出、逐条量得出。
   * 还有一件跟着关掉:**盘内不再画坐标**(`drawCoordinates`),那是外面那四条带的活。
   */
  externalRulers?: boolean;
  /**
   * 超时判负态:kiosk GamePage 右栏状态条(`.gstatus`)已经说过一遍结果,
   * 棋盘不再叠加半透明遮罩 + 大字(设计稿 05b 棋盘完整可见)。默认 `false`,
   * galaxy 与其它终局态(数子/认输等)逐字不变。
   */
  suppressEndResultOverlay?: boolean;
  /** Reports that the visible canvas has finished drawing this game-state node. */
  onPaintedNode?: (nodeId: number) => void;
  /** Local screen selection; never added to the authoritative game-state stones. */
  previewMove?: { x: number; y: number; color: 'B' | 'W' } | null;
  interactionDisabled?: boolean;
}

function drawFallbackStone(ctx: CanvasRenderingContext2D, x: number, y: number, radius: number, player: string) {
  ctx.beginPath();
  ctx.arc(x, y, radius * 0.95, 0, Math.PI * 2);
  ctx.fillStyle = player === 'B' ? '#000' : '#fff';
  ctx.fill();
  if (player !== 'B') {
    ctx.strokeStyle = '#000';
    ctx.lineWidth = 1;
    ctx.stroke();
  }
}

const EVAL_COLORS = [
  "rgba(150, 50, 140, 0.85)", // Purple > 12 (blunder)
  "rgba(225, 107, 92, 0.85)",  // Red > 6 (big mistake)
  "rgba(212, 165, 116, 0.85)", // Warm orange > 3 (mistake)
  "rgba(232, 200, 100, 0.85)", // Yellow > 1.5 (inaccuracy)
  "rgba(171, 200, 100, 0.85)", // Light Green > 0.5 (ok)
  "rgba(74, 107, 92, 0.85)",   // Jade green <= 0.5 (excellent)
];

export type StandaloneBoardProps = Omit<BoardProps, 'gameState' | 'onMove' | 'analysisToggles'> & {
  gameState?: GameState;
  onMove?: (x: number, y: number) => void;
  analysisToggles?: Record<string, boolean>;
  boardSize?: number;
  stones?: GameState['stones'];
  width?: number;
  height?: number;
};

const DEFAULT_ANALYSIS_TOGGLES: Record<string, boolean> = {};
const NOOP_MOVE = () => {};

const Board: React.FC<BoardProps | StandaloneBoardProps> = ({
  gameState: rawGameState, onMove = NOOP_MOVE, onNavigate, analysisToggles = DEFAULT_ANALYSIS_TOGGLES,
  boardSize: fallbackBoardSize = 19, stones: fallbackStones = [], width: explicitWidth, height: explicitHeight,
  playerColor, engineOverlay = null,
  hintMoves = null, rankedCandidates = null,
  externalRulers = false, suppressEndResultOverlay = false, onPaintedNode,
  previewMove = null, interactionDisabled = false,
}) => {
  const gameState = React.useMemo<GameState>(() => rawGameState ?? ({
    game_id: 'standalone',
    board_size: [fallbackBoardSize, fallbackBoardSize],
    komi: 7.5,
    handicap: 0,
    ruleset: 'chinese',
    current_node_id: 0,
    current_node_index: 0,
    history: [],
    player_to_move: 'B',
    stones: fallbackStones,
    last_move: null,
    prisoner_count: { B: 0, W: 0 },
    analysis: null,
    commentary: '',
    is_root: true,
    is_pass: false,
    end_result: null,
    children: [],
    ghost_stones: [],
    players_info: {
      B: { player_type: 'player:human', player_subtype: 'human', name: 'Black', calculated_rank: null, periods_used: 0, main_time_used: 0 },
      W: { player_type: 'player:human', player_subtype: 'human', name: 'White', calculated_rank: null, periods_used: 0, main_time_used: 0 },
    },
    note: '',
    ui_state: {
      show_children: false, show_dots: false, show_hints: false, show_policy: false,
      show_ownership: false, show_move_numbers: false, show_coordinates: true, zen_mode: false,
    },
    language: 'cn',
  }), [rawGameState, fallbackBoardSize, fallbackStones]);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const digitFont = useKioskCanvasDigits(canvasRef);
  const containerRef = useRef<HTMLDivElement>(null);
  const imagesRef = useRef<Record<string, HTMLImageElement>>({});
  const explicitSize = explicitWidth && explicitHeight
    ? Math.max(200, Math.min(1200, Math.floor(Math.min(explicitWidth, explicitHeight))))
    : null;
  const [canvasSize, setCanvasSize] = useState(explicitSize ?? 800);
  const [dpr, setDpr] = useState(() => (typeof window !== 'undefined' ? Math.max(1, window.devicePixelRatio || 1) : 1));
  const [imagesReady, setImagesReady] = useState(false);
  const [assetsVersion, setAssetsVersion] = useState(0);
  const { boardStyle, stoneStyle } = useBoardAppearance();
  const { t } = useTranslation();

  // Translate game result
  const translateResult = (result: string): string => {
    if (result.includes('W+R')) return t('game:white_wins_resign', 'White wins by resignation');
    if (result.includes('B+R')) return t('game:black_wins_resign', 'Black wins by resignation');
    if (result.includes('W+T')) return t('game:white_wins_timeout', 'White wins by timeout');
    if (result.includes('B+T')) return t('game:black_wins_timeout', 'Black wins by timeout');
    if (result.match(/W\+[\d.]+/)) return result.replace(/W\+([\d.]+)/, (_, n) => t('game:white_wins_points', `White wins by ${n} points`).replace('{n}', n));
    if (result.match(/B\+[\d.]+/)) return result.replace(/B\+([\d.]+)/, (_, n) => t('game:black_wins_points', `Black wins by ${n} points`).replace('{n}', n));
    return result;
  };

  useEffect(() => {
    let cancelled = false;
    loadBoardImages(boardStyle, stoneStyle).then(images => {
      if (!cancelled) {
        imagesRef.current = images;
        setImagesReady(true);
        setAssetsVersion(v => v + 1);
      }
    });
    return () => { cancelled = true; };
  }, [boardStyle, stoneStyle]);

  // Track container size and devicePixelRatio for responsive crisp canvas
  useEffect(() => {
    const updateCanvasSize = () => {
      const nextDpr = typeof window !== 'undefined' ? Math.max(1, window.devicePixelRatio || 1) : 1;
      setDpr(nextDpr);
      if (explicitSize !== null) {
        setCanvasSize(explicitSize);
        return;
      }
      if (containerRef.current) {
        const { width, height } = containerRef.current.getBoundingClientRect();
        // Use the smaller dimension to keep the board square, minus padding
        // (externalRulers: no padding — the canvas fills the 460 play area exactly).
        const size = Math.floor(Math.min(width, height) - (externalRulers ? 0 : 8));
        // Clamp between 200 and 1200 for reasonable bounds
        setCanvasSize(Math.max(200, Math.min(1200, size)));
      }
    };

    updateCanvasSize();

    // ResizeObserver for container size changes
    const resizeObserver = new ResizeObserver(updateCanvasSize);
    if (containerRef.current) {
      resizeObserver.observe(containerRef.current);
    }

    // Window resize event for cross-monitor moves and DPI changes
    window.addEventListener('resize', updateCanvasSize);

    // Handle visibility changes (e.g., tab switching, monitor changes)
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'visible') {
        // Delay to let layout settle after monitor change
        setTimeout(updateCanvasSize, 100);
      }
    };
    document.addEventListener('visibilitychange', handleVisibilityChange);

    return () => {
      resizeObserver.disconnect();
      window.removeEventListener('resize', updateCanvasSize);
      document.removeEventListener('visibilitychange', handleVisibilityChange);
    };
  }, [externalRulers, explicitSize]);

  // Add a ref for animation time
  const startTimeRef = useRef<number>(Date.now());
  // Hover position for ghost stone preview
  const hoverPosRef = useRef<{ x: number; y: number } | null>(null);

  useLayoutEffect(() => {
    renderBoard();
  }, [gameState, analysisToggles, canvasSize, dpr, engineOverlay, hintMoves, rankedCandidates, externalRulers, suppressEndResultOverlay, imagesReady, assetsVersion, boardStyle, stoneStyle, previewMove, interactionDisabled, digitFont]);

  useEffect(() => {
    // Only run animation when pulsing hints are visible (~10fps is enough for pulse)
    const needsAnimation = (hintMoves && hintMoves.length > 0) || (analysisToggles.hints && gameState?.analysis?.moves?.length > 0);
    if (needsAnimation) {
      const interval = setInterval(renderBoard, 100);
      return () => clearInterval(interval);
    }
  }, [gameState, analysisToggles, canvasSize, dpr, engineOverlay, hintMoves, rankedCandidates, externalRulers, suppressEndResultOverlay, imagesReady, assetsVersion, boardStyle, stoneStyle, previewMove, interactionDisabled, digitFont]);

  const boardLayout = (logicalSize: number, boardSize: number) => {
    const m = externalRulers ? 0.5 : 1.5;
    const gridMargins = { x: [m, m], y: [m, m] }; // Symmetric: Left/Right, Bottom/Top
    const xGridSpaces = boardSize - 1 + gridMargins.x[0] + gridMargins.x[1];
    const yGridSpaces = boardSize - 1 + gridMargins.y[0] + gridMargins.y[1];
    const raw = Math.min(logicalSize / xGridSpaces, logicalSize / yGridSpaces);
    const gridSize = externalRulers ? raw : Math.floor(raw);
    const boardWidth = xGridSpaces * gridSize;
    const boardHeight = yGridSpaces * gridSize;
    const offsetX = Math.round((logicalSize - boardWidth) / 2);
    const offsetY = Math.round((logicalSize - boardHeight) / 2);
    return { gridMargins, gridSize, boardWidth, boardHeight, offsetX, offsetY };
  };

  const gridToCanvas = (layout: any, x: number, y: number, boardSize: number) => {
    const invertedY = boardSize - 1 - y;
    const px = layout.offsetX + (layout.gridMargins.x[0] + x) * layout.gridSize;
    const py = layout.offsetY + (layout.gridMargins.y[1] + invertedY) * layout.gridSize;
    return { x: px, y: py };
  };

  const getEvalClass = (scoreLoss: number) => {
    const thresholds = [12, 6, 3, 1.5, 0.5, 0];
    for (let i = 0; i < thresholds.length; i++) {
      if (scoreLoss >= thresholds[i]) return i;
    }
    return 5;
  };

  const renderBoard = () => {
    const canvas = canvasRef.current;
    if (!canvas || !gameState) return;
    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const boardSize = gameState.board_size[0];
    const layout = boardLayout(canvasSize, boardSize);
    const palette = getBoardStylePalette(boardStyle);

    if (typeof ctx.setTransform === 'function') {
      ctx.setTransform(1, 0, 0, 1, 0, 0);
    }
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    if (typeof ctx.setTransform === 'function') {
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }

    // Background
    if (imagesRef.current.board) {
      ctx.fillStyle = palette.woodFill;
      ctx.fillRect(layout.offsetX, layout.offsetY, layout.boardWidth, layout.boardHeight);
      ctx.drawImage(imagesRef.current.board, layout.offsetX, layout.offsetY, layout.boardWidth, layout.boardHeight);
    } else if (layout.offsetX > 0 || layout.offsetY > 0) {
      ctx.fillStyle = palette.woodFill;
      ctx.fillRect(layout.offsetX, layout.offsetY, layout.boardWidth, layout.boardHeight);
    }

    // Grid, Stars, Coordinates
    drawGrid(ctx, layout, boardSize);
    drawStars(ctx, layout, boardSize);
    // externalRulers: 坐标由外面那四条 `.kiosk-board__ruler` 画,盘内不再画一遍。
    if (analysisToggles.coords && !externalRulers) {
      drawCoordinates(ctx, layout, boardSize);
    }

    // ... Ownership, Policy, Hints ...
    if (analysisToggles.ownership && gameState.analysis?.ownership) {
      // ... same as before ...
      const ownership = gameState.analysis.ownership;
      for (let y = 0; y < boardSize; y++) {
        for (let x = 0; x < boardSize; x++) {
          const val = ownership[y][x];
          if (Math.abs(val) > 0.05) {
            const pos = gridToCanvas(layout, x, y, boardSize);
            const alpha = Math.abs(val) * 0.4;
            ctx.fillStyle = val > 0 ? `rgba(0,0,0,${alpha})` : `rgba(255,255,255,${alpha})`;
            ctx.fillRect(pos.x - layout.gridSize / 2, pos.y - layout.gridSize / 2, layout.gridSize, layout.gridSize);
          }
        }
      }
    }

    // Engine analysis overlay — area/judge ownership (kiosk engineMode; drawn under
    // stones like the local ownership block above). NO flip: col/row pass straight
    // into gridToCanvas, same space as gameState.stones.
    if (engineOverlay?.kind === 'area') {
      engineOverlay.ownership.forEach(({ col, row, value }) => {
        if (Math.abs(value) > 0.05) {
          const pos = gridToCanvas(layout, col, row, boardSize);
          const alpha = Math.min(0.5, Math.abs(value) * 0.5);
          ctx.fillStyle = value > 0 ? `rgba(0,0,0,${alpha})` : `rgba(255,255,255,${alpha})`;
          ctx.fillRect(pos.x - layout.gridSize / 2, pos.y - layout.gridSize / 2, layout.gridSize, layout.gridSize);
        }
      });
    } else if (engineOverlay?.kind === 'judge') {
      engineOverlay.ownership.forEach(({ col, row, owner }) => {
        if (owner === 'U') return;
        const pos = gridToCanvas(layout, col, row, boardSize);
        const alpha = 0.35;
        ctx.fillStyle = owner === 'B' ? `rgba(0,0,0,${alpha})` : `rgba(255,255,255,${alpha})`;
        ctx.fillRect(pos.x - layout.gridSize / 2, pos.y - layout.gridSize / 2, layout.gridSize, layout.gridSize);
      });
    }

    // Policy Heatmap
    if (analysisToggles.policy && gameState.analysis?.policy) {
      const policy = gameState.analysis.policy;
      for (let y = 0; y < boardSize; y++) {
        for (let x = 0; x < boardSize; x++) {
          const prob = policy[y][x];
          if (prob > 0.001) {
            const pos = gridToCanvas(layout, x, y, boardSize);
            const polOrder = Math.max(0, 5 + Math.floor(Math.log10(Math.max(1e-9, prob - 1e-9))));
            ctx.fillStyle = EVAL_COLORS[polOrder].replace("0.8", "0.5");
            ctx.beginPath();
            ctx.arc(pos.x, pos.y, layout.gridSize * 0.3, 0, Math.PI * 2);
            ctx.fill();
            
            if (prob > 0.01) {
              ctx.fillStyle = polOrder >= 3 ? "black" : "white";
              ctx.font = `${Math.max(6, layout.gridSize * 0.2)}px ${digitFont}sans-serif`;
              ctx.fillText(`${(prob * 100).toFixed(0)}%`, pos.x, pos.y);
            }
          }
        }
      }
    }

    // Hints (Top Moves) — synchronized with physical Red (1st) / Yellow (2nd) / Green (3rd) LEDs
    const explicitHintMoves = hintMoves && hintMoves.length > 0 ? hintMoves : null;
    const toggleHintMoves = !explicitHintMoves && analysisToggles.hints && gameState.analysis?.moves
      ? gameState.analysis.moves.slice(0, gameState.trainer_settings?.max_top_moves_on_board || 3)
      : null;
    const activeHintMoves = explicitHintMoves ?? toggleHintMoves;
    if (activeHintMoves && activeHintMoves.length > 0) {
      const time = (Date.now() - startTimeRef.current) / 1000; // time in seconds

      activeHintMoves.forEach((move: any, index: number) => {
        if (!move.coords) return;
        const pos = gridToCanvas(layout, move.coords[0], move.coords[1], boardSize);
        const radius = layout.gridSize * 0.42;
        const rankPalette = HINT_CANDIDATE_PALETTE[index];
        const evalClass = getEvalClass(move.scoreLoss ?? 0);
        const fallbackColor = EVAL_COLORS[evalClass];

        // Radial gradient using rank palette (Red 1st, Yellow 2nd, Green 3rd; fallback eval color)
        const grad = ctx.createRadialGradient(pos.x - radius * 0.3, pos.y - radius * 0.3, radius * 0.1, pos.x, pos.y, radius);
        grad.addColorStop(0, rankPalette ? rankPalette.fill0 : fallbackColor.replace("0.85", "0.95"));
        grad.addColorStop(1, rankPalette ? rankPalette.fill1 : fallbackColor.replace("0.85", "1.0"));
        ctx.fillStyle = grad;

        ctx.beginPath();
        ctx.arc(pos.x, pos.y, radius, 0, Math.PI * 2);
        ctx.fill();

        if (rankPalette && index > 0) {
          ctx.strokeStyle = rankPalette.stroke;
          ctx.lineWidth = Math.max(1.5, layout.gridSize * 0.05);
          ctx.stroke();
        }

        // Best move highlight - Dynamic Pulsing Ring
        if (index === 0) {
          const pulse = Math.sin(time * 3) * 0.5 + 0.5; // 0 to 1 pulse
          
          // Layer 1: Core White Ring
          ctx.strokeStyle = `rgba(255, 255, 255, ${0.8 + pulse * 0.2})`;
          ctx.lineWidth = Math.max(2.5, layout.gridSize * 0.08);
          ctx.beginPath();
          ctx.arc(pos.x, pos.y, radius + 1, 0, Math.PI * 2);
          ctx.stroke();
          
          // Layer 2: Outer Glow
          ctx.strokeStyle = `rgba(255, 255, 255, ${0.2 + pulse * 0.2})`;
          ctx.lineWidth = 3;
          ctx.beginPath();
          ctx.arc(pos.x, pos.y, radius + 3 + pulse * 2, 0, Math.PI * 2);
          ctx.stroke();

          // Layer 3: Soft Wide Aura
          ctx.strokeStyle = `rgba(255, 255, 255, ${0.05 + pulse * 0.05})`;
          ctx.lineWidth = 6;
          ctx.beginPath();
          ctx.arc(pos.x, pos.y, radius + 6 + pulse * 4, 0, Math.PI * 2);
          ctx.stroke();
        }

        // Text - Two lines
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";

        const isDarkBg = evalClass <= 2 || evalClass === 5;
        const mainTextColor = rankPalette ? rankPalette.textMain : (isDarkBg ? "rgba(255, 255, 255, 0.95)" : "rgba(0, 0, 0, 0.95)");
        const secondaryTextColor = rankPalette ? rankPalette.textSub : (isDarkBg ? "rgba(255, 255, 255, 0.85)" : "rgba(0, 0, 0, 0.85)");

        // Consistent font size for balance
        const fontSize = Math.max(7, layout.gridSize * 0.28);

        // Top line: Winrate (Monospace for precision)
        ctx.font = `bold ${fontSize}px ${digitFont}'IBM Plex Mono', monospace`;
        ctx.fillStyle = mainTextColor;
        const winrateText = typeof move.winrate === 'number' ? (move.winrate * 100).toFixed(1) : `${index + 1}`;
        ctx.fillText(winrateText, pos.x, pos.y - layout.gridSize * 0.12);

        // Bottom line: Visits or Score Lead (Sans-serif for reference)
        ctx.font = `600 ${fontSize}px ${digitFont}'Manrope', sans-serif`;
        ctx.fillStyle = secondaryTextColor;
        const rawScoreLead = move.score_lead ?? move.scoreLead;
        const subText = typeof move.visits === 'number'
          ? (move.visits >= 1000 ? `${(move.visits / 1000).toFixed(1)}k` : move.visits.toString())
          : typeof rawScoreLead === 'number'
            ? `${rawScoreLead >= 0 ? '+' : ''}${rawScoreLead.toFixed(1)}`
            : '';
        ctx.fillText(subText, pos.x, pos.y + layout.gridSize * 0.18);
      });
    }

    // Stones
    const stoneSize = layout.gridSize * 0.505;
    gameState.stones.forEach(([player, coords, scoreLoss, moveNumber], index) => {
      if (!coords) return;
      const pos = gridToCanvas(layout, coords[0], coords[1], boardSize);
      const img = stoneImage(player === "B" ? "B" : "W", coords[0], coords[1], boardSize, player === "B" ? imagesRef.current.blackStone : imagesRef.current.whiteStone, stoneStyle);
      if (player !== "B" && stoneStyle === "jade-agate" && img) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(pos.x + stoneSize * 0.14, pos.y + stoneSize * 0.16, stoneSize * 0.86, 0, Math.PI * 2);
        ctx.fillStyle = "rgba(255, 243, 210, 0.28)";
        ctx.fill();
        ctx.restore();
      }
      if (img) drawStoneSprite(ctx, img, pos.x, pos.y, stoneSize, boardSize, coords[0], coords[1]);
      else drawFallbackStone(ctx, pos.x, pos.y, stoneSize, player);

      // Move numbers for all stones
      if (analysisToggles.numbers) {
        ctx.fillStyle = player === "B" ? "white" : "black";
        // Larger font size for better readability
        ctx.font = `bold ${Math.max(11, layout.gridSize * 0.38)}px ${digitFont}sans-serif`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        // Use the actual move number from backend if available, fallback to index+1
        const numToDisplay = moveNumber !== null && moveNumber !== undefined ? moveNumber : index + 1;
        // Center the text on the stone consistently for all moves
        ctx.fillText(numToDisplay.toString(), pos.x, pos.y);
      }

      // Eval dots
      if (analysisToggles.eval && scoreLoss !== null && scoreLoss !== undefined) {
        const evalClass = getEvalClass(scoreLoss);
        const color = EVAL_COLORS[evalClass];
        const dotRadius = layout.gridSize * 0.15;
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.arc(pos.x, pos.y, dotRadius, 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = "rgba(0,0,0,0.5)";
        ctx.lineWidth = 1;
        ctx.stroke();
      }
    });

    if (rankedCandidates) {
      for (const { coords, rank } of rankedCandidates) {
        const pos = gridToCanvas(layout, coords[0], coords[1], boardSize);
        drawRankedCandidate(ctx, pos.x, pos.y, layout.gridSize, rank, digitFont);
      }
    }

    // Engine analysis overlay — options/variation (kiosk engineMode; drawn AFTER
    // stones so markers sit on top). NO flip: same (col,row) space as gameState.stones.
    if (engineOverlay?.kind === 'options' && !rankedCandidates) {
      engineOverlay.candidates.forEach((c, index) => {
        const pos = gridToCanvas(layout, c.col, c.row, boardSize);
        const radius = layout.gridSize * 0.42;
        const rankPalette = HINT_CANDIDATE_PALETTE[index];

        ctx.beginPath();
        ctx.arc(pos.x, pos.y, radius, 0, Math.PI * 2);
        ctx.fillStyle = rankPalette ? rankPalette.fill1 : "rgba(16,24,21,0.78)";
        ctx.fill();
        ctx.lineWidth = Math.max(1.5, layout.gridSize * 0.05);
        ctx.strokeStyle = rankPalette ? rankPalette.stroke : "rgba(88,181,122,0.75)";
        ctx.stroke();

        ctx.fillStyle = rankPalette ? rankPalette.textMain : "rgba(238,243,241,0.92)";
        ctx.font = `bold ${Math.max(9, layout.gridSize * 0.32)}px ${digitFont}sans-serif`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(`${(c.prob * 100).toFixed(0)}`, pos.x, pos.y);
      });
    } else if (engineOverlay?.kind === 'variation') {
      const sequence = engineOverlay.sequence;
      const startColor = gameState.player_to_move === 'W' ? 'W' : 'B';
      const oppositeColor = (color: string) => (color === 'B' ? 'W' : 'B');

      // Dashed connector lines between consecutive points
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(238,243,241,0.5)";
      ctx.lineWidth = Math.max(1, layout.gridSize * 0.04);
      for (let i = 1; i < sequence.length; i++) {
        const prev = gridToCanvas(layout, sequence[i - 1].col, sequence[i - 1].row, boardSize);
        const cur = gridToCanvas(layout, sequence[i].col, sequence[i].row, boardSize);
        ctx.beginPath();
        ctx.moveTo(prev.x, prev.y);
        ctx.lineTo(cur.x, cur.y);
        ctx.stroke();
      }
      ctx.restore();

      // Numbered stones, alternating from the side to move
      sequence.forEach((pt, index) => {
        const pos = gridToCanvas(layout, pt.col, pt.row, boardSize);
        const stoneColor = index % 2 === 0 ? startColor : oppositeColor(startColor);
        const radius = layout.gridSize * 0.42;

        ctx.beginPath();
        ctx.arc(pos.x, pos.y, radius, 0, Math.PI * 2);
        ctx.fillStyle = stoneColor === 'B' ? "rgba(20,24,22,0.95)" : "rgba(240,240,236,0.95)";
        ctx.fill();
        ctx.lineWidth = Math.max(1, layout.gridSize * 0.03);
        ctx.strokeStyle = "rgba(88,181,122,0.85)";
        ctx.stroke();

        ctx.fillStyle = stoneColor === 'B' ? "#fff" : "#111";
        ctx.font = `bold ${Math.max(9, layout.gridSize * 0.34)}px ${digitFont}sans-serif`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(`${index + 1}`, pos.x, pos.y);
      });
    }

    // Ghost Stones
    if (analysisToggles.children && gameState.ghost_stones) {
      ctx.globalAlpha = 0.5;
      gameState.ghost_stones.forEach(([player, coords]) => {
        if (!coords) return;
        const pos = gridToCanvas(layout, coords[0], coords[1], boardSize);
        const img = stoneImage(player === "B" ? "B" : "W", coords[0], coords[1], boardSize, player === "B" ? imagesRef.current.blackStone : imagesRef.current.whiteStone, stoneStyle);
        if (img) drawStoneSprite(ctx, img, pos.x, pos.y, stoneSize, boardSize, coords[0], coords[1]);
        else drawFallbackStone(ctx, pos.x, pos.y, stoneSize, player);
      });
      ctx.globalAlpha = 1.0;
    }

    // Last Move
    const lastStone = gameState.last_move && gameState.stones.find(s => s[1] && s[1][0] === gameState.last_move![0] && s[1][1] === gameState.last_move![1]);
    if (gameState.last_move && lastStone && !previewMove) {
      const pos = gridToCanvas(layout, gameState.last_move[0], gameState.last_move[1], boardSize);
      const lastPlayer = lastStone[0];

      const circleRadius = layout.gridSize * 0.35;

      // Outer glow for emphasis
      ctx.shadowColor = lastPlayer === "B" ? "rgba(255, 255, 255, 0.4)" : "rgba(0, 0, 0, 0.4)";
      ctx.shadowBlur = 8;

      ctx.beginPath();
      ctx.arc(pos.x, pos.y, circleRadius, 0, Math.PI * 2);
      ctx.strokeStyle = lastPlayer === "B" ? "rgba(255, 255, 255, 0.95)" : "rgba(0, 0, 0, 0.95)";
      ctx.lineWidth = Math.max(2.5, layout.gridSize * 0.09);
      ctx.stroke();

      // Reset shadow
      ctx.shadowColor = "transparent";
      ctx.shadowBlur = 0;
    }

    // Hover ghost stone preview
    if (hoverPosRef.current && !previewMove && !interactionDisabled && !gameState.end_result
        && (!playerColor || gameState.player_to_move === playerColor)) {
      const { x: hx, y: hy } = hoverPosRef.current;
      if (hx >= 0 && hx < boardSize && hy >= 0 && hy < boardSize) {
        // Check if position is empty
        const occupied = gameState.stones.some(s => s[1] && s[1][0] === hx && s[1][1] === hy);
        if (!occupied) {
          const ghostColor = gameState.player_to_move === 'W' ? 'W' : 'B';
          const pos = gridToCanvas(layout, hx, hy, boardSize);
          ctx.save();
          ctx.globalAlpha = 0.5;
          const img = stoneImage(ghostColor, hx, hy, boardSize, ghostColor === 'B' ? imagesRef.current.blackStone : imagesRef.current.whiteStone, stoneStyle);
          if (img) {
            drawStoneSprite(ctx, img, pos.x, pos.y, stoneSize, boardSize, hx, hy);
          } else {
            ctx.beginPath();
            ctx.arc(pos.x, pos.y, stoneSize * 0.95, 0, Math.PI * 2);
            ctx.fillStyle = ghostColor === 'B' ? '#000' : '#fff';
            ctx.fill();
          }
          ctx.restore();
        }
      }
    }

    if (previewMove) {
      const pos = gridToCanvas(layout, previewMove.x, previewMove.y, boardSize);
      ctx.save();
      ctx.globalAlpha = 0.75;
      const img = stoneImage(previewMove.color, previewMove.x, previewMove.y, boardSize, previewMove.color === 'B' ? imagesRef.current.blackStone : imagesRef.current.whiteStone, stoneStyle);
      if (img) drawStoneSprite(ctx, img, pos.x, pos.y, stoneSize, boardSize, previewMove.x, previewMove.y);
      else drawFallbackStone(ctx, pos.x, pos.y, stoneSize, previewMove.color);
      ctx.globalAlpha = 1;
      ctx.beginPath();
      ctx.arc(pos.x, pos.y, layout.gridSize * 0.35, 0, Math.PI * 2);
      ctx.strokeStyle = previewMove.color === 'B' ? '#fff' : '#101a14';
      ctx.lineWidth = Math.max(2.5, layout.gridSize * 0.09);
      ctx.stroke();
      ctx.restore();
    }

    // Game End Result
    if (gameState.end_result && !gameState.awaiting_count && !suppressEndResultOverlay) {
      const centerX = layout.offsetX + layout.boardWidth / 2;
      const centerY = layout.offsetY + layout.boardHeight / 2;

      // Overlay
      ctx.fillStyle = "rgba(0, 0, 0, 0.6)";
      ctx.fillRect(0, 0, canvasSize, canvasSize);

      // Text
      ctx.fillStyle = "white";
      const fontSize = layout.gridSize * 1.2;
      ctx.font = `bold ${fontSize}px ${digitFont}sans-serif`;
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";

      const translatedResult = translateResult(gameState.end_result);
      const lines = translatedResult.split('\n');
      if (lines.length > 1) {
        lines.forEach((line, i) => {
          ctx.fillText(line, centerX, centerY + (i - (lines.length - 1) / 2) * fontSize * 1.2);
        });
      } else {
        ctx.fillText(translatedResult, centerX, centerY);
      }
    }
    // A state-only redraw can run before the image assets finish loading. Do not release
    // kiosk move audio until the stone image for this node can actually be visible.
    if (imagesRef.current.board && imagesRef.current.blackStone && imagesRef.current.whiteStone) {
      onPaintedNode?.(gameState.current_node_id);
    }
  };

  // Helper draw functions
  const drawGrid = (ctx: CanvasRenderingContext2D, layout: any, boardSize: number) => {
    const palette = getBoardStylePalette(boardStyle);
    ctx.strokeStyle = palette.gridColor;
    ctx.lineWidth = 1.2;
    ctx.lineCap = "round";

    for (let i = 0; i < boardSize; i++) {
      const start = gridToCanvas(layout, i, 0, boardSize);
      const end = gridToCanvas(layout, i, boardSize - 1, boardSize);
      ctx.beginPath();
      ctx.moveTo(Math.round(start.x) + 0.5, Math.round(start.y) + 0.5);
      ctx.lineTo(Math.round(end.x) + 0.5, Math.round(end.y) + 0.5);
      ctx.stroke();
    }
    for (let j = 0; j < boardSize; j++) {
      const start = gridToCanvas(layout, 0, j, boardSize);
      const end = gridToCanvas(layout, boardSize - 1, j, boardSize);
      ctx.beginPath();
      ctx.moveTo(Math.round(start.x) + 0.5, Math.round(start.y) + 0.5);
      ctx.lineTo(Math.round(end.x) + 0.5, Math.round(end.y) + 0.5);
      ctx.stroke();
    }
  };

  const drawStars = (ctx: CanvasRenderingContext2D, layout: any, boardSize: number) => {
    const stars = boardSize === 19 ? [3, 9, 15] : boardSize === 13 ? [3, 6, 9] : boardSize === 9 ? [2, 4, 6] : [];
    const palette = getBoardStylePalette(boardStyle);
    ctx.fillStyle = palette.starColor;
    const starRadius = layout.gridSize * 0.11;
    stars.forEach(x => stars.forEach(y => {
      const pos = gridToCanvas(layout, x, y, boardSize);
      ctx.beginPath();
      ctx.arc(pos.x, pos.y, starRadius, 0, Math.PI * 2);
      ctx.fill();
    }));
  };

  const drawCoordinates = (ctx: CanvasRenderingContext2D, layout: any, boardSize: number) => {
    const letters = "ABCDEFGHJKLMNOPQRSTUVWXYZ".split("");
    const palette = getBoardStylePalette(boardStyle);
    ctx.fillStyle = palette.coordColor;
    ctx.font = `600 ${Math.max(12, layout.gridSize * 0.45)}px ${digitFont}'IBM Plex Mono', monospace`;
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    // Letters - BOTTOM
    for (let i = 0; i < boardSize; i++) {
      const pos = gridToCanvas(layout, i, 0, boardSize);
      ctx.fillText(letters[i], pos.x, layout.offsetY + layout.boardHeight - layout.gridSize * 0.5);
    }

    // Letters - TOP
    for (let i = 0; i < boardSize; i++) {
      const pos = gridToCanvas(layout, i, boardSize - 1, boardSize);
      ctx.fillText(letters[i], pos.x, layout.offsetY + layout.gridSize * 0.5);
    }

    // Numbers - LEFT
    for (let j = 0; j < boardSize; j++) {
      const pos = gridToCanvas(layout, 0, j, boardSize);
      ctx.fillText((j + 1).toString(), layout.offsetX + layout.gridSize * 0.5, pos.y);
    }

    // Numbers - RIGHT
    for (let j = 0; j < boardSize; j++) {
      const pos = gridToCanvas(layout, boardSize - 1, j, boardSize);
      ctx.fillText((j + 1).toString(), layout.offsetX + layout.boardWidth - layout.gridSize * 0.5, pos.y);
    }
  };


  const canvasToGridPos = (event: React.MouseEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current;
    if (!canvas) return null;
    const rect = canvas.getBoundingClientRect();
    const rectW = rect.width || canvasSize;
    const rectH = rect.height || canvasSize;
    const scaleX = canvasSize / rectW;
    const scaleY = canvasSize / rectH;
    const x = (event.clientX - rect.left) * scaleX;
    const y = (event.clientY - rect.top) * scaleY;
    const boardSize = gameState.board_size[0];
    const layout = boardLayout(canvasSize, boardSize);
    const relX = (x - layout.offsetX) / layout.gridSize - layout.gridMargins.x[0];
    const relY = (y - layout.offsetY) / layout.gridSize - layout.gridMargins.y[1];
    const gridX = Math.round(relX);
    const invertedY = Math.round(relY);
    const gridY = boardSize - 1 - invertedY;
    if (gridX >= 0 && gridX < boardSize && gridY >= 0 && gridY < boardSize) {
      return { x: gridX, y: gridY };
    }
    return null;
  };

  const handleMouseMove = (event: React.MouseEvent<HTMLCanvasElement>) => {
    const pos = canvasToGridPos(event);
    hoverPosRef.current = pos;
    renderBoard();
  };

  const handleMouseLeave = () => {
    hoverPosRef.current = null;
    renderBoard();
  };

  const handleCanvasClick = (event: React.MouseEvent<HTMLCanvasElement>) => {
    if (interactionDisabled) return;
    if (gameState.end_result) return;
    if (playerColor && gameState.player_to_move !== playerColor) return;
    const pos = canvasToGridPos(event);
    if (pos) {
      const action = resolveBoardIntersectionAction(gameState, pos.x, pos.y, Boolean(onNavigate));
      if (action.kind === 'move') {
        onMove(action.x, action.y);
      } else if (action.kind === 'navigate') {
        onNavigate?.(action.nodeId);
      }
    }
  };

  const bufferSize = Math.round(canvasSize * dpr);

  return (
    <div
      ref={containerRef}
      style={{
        width: '100%',
        height: '100%',
        display: 'flex',
        justifyContent: 'center',
        alignItems: 'center',
        padding: externalRulers ? 0 : '4px'
      }}
    >
      <canvas
        data-preview-coord={previewMove ? `${previewMove.x},${previewMove.y}` : undefined}
        ref={canvasRef}
        width={bufferSize}
        height={bufferSize}
        onClick={handleCanvasClick}
        onMouseMove={handleMouseMove}
        onMouseLeave={handleMouseLeave}
        style={{
          width: `${canvasSize}px`,
          height: `${canvasSize}px`,
          maxWidth: '100%',
          maxHeight: '100%',
          display: 'block',
          // externalRulers: 圆角和投影归 `.kiosk-board` 那个木框管(它自己 `border-radius:8px`
          // + `overflow:hidden`)。盘再来一层 4px 圆角会在木框内缘露出四个缺口。
          borderRadius: externalRulers ? 0 : '4px',
          boxShadow: externalRulers ? 'none' : '0 8px 32px rgba(0, 0, 0, 0.4), 0 0 80px rgba(212, 165, 116, 0.05)',
          cursor: 'pointer'
        }}
      />
    </div>
  );
};

export default Board;
