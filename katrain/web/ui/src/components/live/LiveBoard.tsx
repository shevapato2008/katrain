import type { RankedCandidatePoint } from '../../features/analysis/kioskCandidates';
import { useKioskCanvasDigits } from '../../kiosk/typography/useKioskCanvasDigits';
import { drawRankedCandidate } from '../board/drawRankedCandidate';
import { drawStoneSprite, loadBoardImages, stoneImage } from '../board/boardUtils';
import { type StoneStyleId, useBoardAppearance } from '../board/stoneAppearance';
import { useEffect, useRef, useState } from 'react';
import { Box } from '@mui/material';
import {
  BOARD_ASSETS,
  calculateBoardLayout,
  canvasToGrid,
  gridToCanvas,
  drawBoardBackground,
  drawGrid,
  drawStars,
  drawCoordinates,
  drawStone,
  drawLastMoveMarker,
} from '../board/boardUtils';
import { buildReplayBoardState, parseMove } from '../../utils/goReplay';

// Preserve the replay helpers used by existing 2D and 3D callers.
// eslint-disable-next-line react-refresh/only-export-components
export { buildReplayBoardState, parseMove } from '../../utils/goReplay';

// AI move marker for display on board
export interface AiMoveMarker {
  move: string;
  rank: number; // 1 = best, 2 = second best, etc.
  visits: number;
  winrate: number;
  score_lead: number;
}

export interface LiveBoardProps {
  moves: string[]; // Array of moves in display format (e.g., "Q16", "D4")
  stoneColors?: ('B' | 'W')[]; // Parallel array of stone colors; if absent, alternates B/W
  currentMove: number; // Which move to display up to
  boardSize?: number; // 9, 13, or 19
  showCoordinates?: boolean;
  onIntersectionClick?: (x: number, y: number) => void;
  /** Placement mode rejects existing stones; editing can still select them. */
  rejectOccupiedIntersections?: boolean;
  nextColor?: 'B' | 'W'; // Color of the next stone to place (for hover preview)
  pvMoves?: string[] | null; // Principal variation moves to display as semi-transparent stones
  rankedCandidates?: RankedCandidatePoint[];
  aiMarkers?: AiMoveMarker[] | null; // AI recommended moves to mark on board
  aiMarkerLimit?: number; // Maximum AI markers to display (default 3)
  showAiMarkers?: boolean; // Whether to display AI markers (default true)
  showMoveNumbers?: boolean; // Whether to display move numbers on stones
  handicapCount?: number; // Number of leading setup stones to skip when numbering
  showTerritory?: boolean; // Whether to display territory/ownership overlay
  ownership?: number[][] | null; // 2D grid of ownership values (-1 to 1, positive=Black)
  tryMoves?: string[]; // Try moves for experimentation mode
  onTryMove?: (move: string) => void; // Callback when user places a try move
  // 摆谱 (baipu) guidance overlays. Coordinates are in LiveBoard's native
  // convention (x=0 left, y=0 BOTTOM) — the caller (BaipuSessionPage) converts
  // from canonical (row=0 top) at the boundary. See plan §1.3.
  nextMovePoint?: { x: number; y: number; color: 'B' | 'W' } | null; // pulsing ring on the next point to place (black→red, white→green)
  capturedPositions?: { x: number; y: number }[] | null; // stones the user must physically remove (pulsing blue)
  // Minimum height (px) of the board's flex container. Defaults to 400 (the original
  // floor for full-size boards). Small embeds — e.g. the kiosk 智能棋盘 console preview,
  // ~292px square — must pass a smaller value, otherwise the 400px floor overflows the
  // parent and the board gets clipped.
  minContainerHeight?: number;
  minimumCanvasSize?: number; // Defaults to 400; responsive Galaxy pages can opt in to full scaling.
}

// Jade green color for AI markers (matching play module style)
const AI_MARKER_COLOR = 'rgba(74, 107, 92, 0.85)';

// Draw AI move marker (matching play module style with winrate/visits display)
function drawAiMoveMarker(
  ctx: CanvasRenderingContext2D,
  layout: ReturnType<typeof calculateBoardLayout>,
  x: number,
  y: number,
  boardSize: number,
  rank: number,
  winrate: number,
  visits: number,
  time: number,
  digitFont: string,
) {
  const { x: cx, y: cy } = gridToCanvas(layout, x, y, boardSize);
  const radius = layout.gridSize * 0.42; // Match stone size

  ctx.save();

  // Premium Radial Gradient for the marker (matching play module)
  const grad = ctx.createRadialGradient(cx - radius * 0.3, cy - radius * 0.3, radius * 0.1, cx, cy, radius);
  grad.addColorStop(0, AI_MARKER_COLOR.replace('0.85', '0.95'));
  grad.addColorStop(1, AI_MARKER_COLOR);
  ctx.fillStyle = grad;

  ctx.beginPath();
  ctx.arc(cx, cy, radius, 0, Math.PI * 2);
  ctx.fill();

  // Best move highlight - Dynamic Pulsing Ring (for rank 1)
  if (rank === 1) {
    const pulse = Math.sin(time * 3) * 0.5 + 0.5; // 0 to 1 pulse

    // Layer 1: Core White Ring
    ctx.strokeStyle = `rgba(255, 255, 255, ${0.8 + pulse * 0.2})`;
    ctx.lineWidth = Math.max(2.5, layout.gridSize * 0.08);
    ctx.beginPath();
    ctx.arc(cx, cy, radius + 1, 0, Math.PI * 2);
    ctx.stroke();

    // Layer 2: Outer Glow
    ctx.strokeStyle = `rgba(255, 255, 255, ${0.2 + pulse * 0.2})`;
    ctx.lineWidth = 3;
    ctx.beginPath();
    ctx.arc(cx, cy, radius + 3 + pulse * 2, 0, Math.PI * 2);
    ctx.stroke();

    // Layer 3: Soft Wide Aura
    ctx.strokeStyle = `rgba(255, 255, 255, ${0.05 + pulse * 0.05})`;
    ctx.lineWidth = 6;
    ctx.beginPath();
    ctx.arc(cx, cy, radius + 6 + pulse * 4, 0, Math.PI * 2);
    ctx.stroke();
  }

  // Text - Two lines (matching play module style)
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';

  const mainTextColor = 'rgba(255, 255, 255, 0.95)';
  const secondaryTextColor = 'rgba(255, 255, 255, 0.85)';
  const fontSize = Math.max(7, layout.gridSize * 0.28);

  // Top line: Winrate
  ctx.font = `bold ${fontSize}px ${digitFont}'IBM Plex Mono', monospace`;
  ctx.fillStyle = mainTextColor;
  const winrateText = (winrate * 100).toFixed(1);
  ctx.fillText(winrateText, cx, cy - layout.gridSize * 0.12);

  // Bottom line: Visits
  ctx.font = `600 ${fontSize}px ${digitFont}'Manrope', sans-serif`;
  ctx.fillStyle = secondaryTextColor;
  const visitsText = visits >= 1000 ? `${(visits / 1000).toFixed(1)}k` : visits.toString();
  ctx.fillText(visitsText, cx, cy + layout.gridSize * 0.18);

  ctx.restore();
}

// Draw a semi-transparent PV (principal variation) stone with move number
function drawPvStone(
  ctx: CanvasRenderingContext2D,
  layout: ReturnType<typeof calculateBoardLayout>,
  x: number,
  y: number,
  boardSize: number,
  color: 'B' | 'W',
  moveNumber: number,
  blackImg: HTMLImageElement | null,
  whiteImg: HTMLImageElement | null,
  stoneStyle: StoneStyleId,
  digitFont: string,
) {
  // Use gridToCanvas to get center coordinates (handles Y inversion)
  const { x: cx, y: cy } = gridToCanvas(layout, x, y, boardSize);
  const stoneSize = layout.gridSize * 0.505; // Match actual stone size

  ctx.save();
  ctx.globalAlpha = 0.6; // Semi-transparent

  const img = stoneImage(color, x, y, boardSize, color === 'B' ? blackImg : whiteImg, stoneStyle);
  if (img) {
    // Draw stone image (matching drawStone in boardUtils.ts)
    drawStoneSprite(ctx, img, cx, cy, stoneSize, boardSize, x, y);
  } else {
    // Fallback: draw circle
    ctx.beginPath();
    ctx.arc(cx, cy, stoneSize * 0.95, 0, Math.PI * 2);
    ctx.fillStyle = color === 'B' ? '#1a1a1a' : '#f5f5f5';
    ctx.fill();
    ctx.strokeStyle = color === 'B' ? '#000' : '#ccc';
    ctx.lineWidth = 1;
    ctx.stroke();
  }

  ctx.globalAlpha = 1.0;

  // Draw move number on the stone
  const textColor = color === 'B' ? '#fff' : '#000';
  const fontSize = Math.max(10, Math.min(14, layout.gridSize * 0.4));
  ctx.font = `bold ${fontSize}px ${digitFont}sans-serif`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillStyle = textColor;
  ctx.fillText(String(moveNumber), cx, cy);

  ctx.restore();
}

export default function LiveBoard({
  moves,
  stoneColors,
  currentMove,
  boardSize = 19,
  showCoordinates = true,
  onIntersectionClick,
  rejectOccupiedIntersections = false,
  nextColor,
  pvMoves,
  aiMarkers,
  rankedCandidates,
  aiMarkerLimit = 3,
  showAiMarkers = true,
  showMoveNumbers = false,
  handicapCount = 0,
  showTerritory = false,
  ownership,
  tryMoves,
  onTryMove,
  nextMovePoint,
  capturedPositions,
  minContainerHeight = 400,
  minimumCanvasSize = 400,
}: LiveBoardProps) {
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const digitFont = useKioskCanvasDigits(canvasRef);
  const containerRef = useRef<HTMLDivElement>(null);
  const imagesRef = useRef<Record<string, HTMLImageElement>>({});
  const [canvasSize, setCanvasSize] = useState(600);
  // 坐标交给外壳画时(kiosk 布局 A):边距从 1.5 收回 0.5,且**不许取整** ——
  // 两者要一起改,只改一个照样对不上。详见 `calculateBoardLayout` 的注释。
  const shellDrawsCoordinates = showCoordinates
    ? undefined
    : { margin: 0.5, exact: true };
  const [imagesLoaded, setImagesLoaded] = useState(false);
  const [assetsVersion, setAssetsVersion] = useState(0);
  const { boardStyle, stoneStyle } = useBoardAppearance();
  // Animation ref for pulsing effect timing
  const startTimeRef = useRef<number>(Date.now());
  // Hover position for ghost stone preview
  const hoverPosRef = useRef<{ x: number; y: number } | null>(null);

  // Load images
  useEffect(() => {
    let cancelled = false;
    const fallbackBoard = new Image();
    fallbackBoard.src = BOARD_ASSETS.board;
    loadBoardImages(boardStyle, stoneStyle).then(images => {
      if (!cancelled) {
        imagesRef.current = images;
        setImagesLoaded(true);
        setAssetsVersion(v => v + 1);
      }
    });
    return () => { cancelled = true; };
  }, [boardStyle, stoneStyle]);

  // Track container size
  useEffect(() => {
    const updateSize = () => {
      if (containerRef.current) {
        const { width, height } = containerRef.current.getBoundingClientRect();
        // 外壳画坐标时(kiosk 布局 A)那 8px 内边距要收掉:落子区是 460,盘就得是 460 ——
        // 差 8px 摊到 18 个格上,线和外壳刻度带的字就对不上了(2026-08-23 实测偏 11.9px)。
        const size = Math.floor(Math.min(width, height) - (showCoordinates ? 8 : 0));
        setCanvasSize(Math.max(minimumCanvasSize, Math.min(1200, size)));
      }
    };

    updateSize();
    const observer = new ResizeObserver(updateSize);
    if (containerRef.current) {
      observer.observe(containerRef.current);
    }
    return () => observer.disconnect();
  }, [minimumCanvasSize]);

  // Build board state from moves (with capture handling)
  const buildBoardState = () => buildReplayBoardState(moves, currentMove, boardSize, stoneColors, handicapCount);

  // Render board function
  const renderBoard = () => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    const ctx = canvas.getContext('2d');
    if (!ctx) return;

    const { board, moveNumbers, lastMove, lastPlayer } = buildBoardState();
    const layout = calculateBoardLayout(canvasSize, canvasSize, boardSize, shellDrawsCoordinates);
    const time = (Date.now() - startTimeRef.current) / 1000; // time in seconds for animation

    // Clear canvas
    ctx.clearRect(0, 0, canvasSize, canvasSize);

    // Draw board background
    drawBoardBackground(ctx, layout, imagesRef.current['board'] || null, boardStyle);

    // Draw grid lines
    drawGrid(ctx, layout, boardSize, boardStyle);

    // Draw star points
    drawStars(ctx, layout, boardSize, boardStyle);

    // Draw coordinates
    if (showCoordinates) {
      drawCoordinates(ctx, layout, boardSize, undefined, boardStyle, digitFont);
    }

    // Draw ownership/territory overlay
    if (showTerritory && ownership && ownership.length === boardSize) {
      for (let y = 0; y < boardSize; y++) {
        for (let x = 0; x < boardSize; x++) {
          // ownership is stored with y=0 as top row (screen convention)
          // but gridToCanvas expects y in Go convention (y=0 is bottom)
          // so we invert the y index when reading ownership data
          const ownershipY = boardSize - 1 - y;
          const val = ownership[ownershipY]?.[x] ?? 0;
          if (Math.abs(val) > 0.05) {
            const pos = gridToCanvas(layout, x, y, boardSize);
            const alpha = Math.abs(val) * 0.4;
            // Positive = Black territory, Negative = White territory
            ctx.fillStyle = val > 0 ? `rgba(0, 0, 0, ${alpha})` : `rgba(255, 255, 255, ${alpha})`;
            ctx.fillRect(
              pos.x - layout.gridSize / 2,
              pos.y - layout.gridSize / 2,
              layout.gridSize,
              layout.gridSize
            );
          }
        }
      }
    }

    // Draw stones
    const blackImg = imagesRef.current['blackStone'] || null;
    const whiteImg = imagesRef.current['whiteStone'] || null;

    for (let y = 0; y < boardSize; y++) {
      for (let x = 0; x < boardSize; x++) {
        const stone = board[y][x];
        if (stone) {
          drawStone(ctx, layout, x, y, boardSize, stone as 'B' | 'W', blackImg, whiteImg, stoneStyle);

          // Draw move number on stone if enabled
          if (showMoveNumbers && moveNumbers[y][x]) {
            const pos = gridToCanvas(layout, x, y, boardSize);
            ctx.save();
            ctx.textAlign = 'center';
            ctx.textBaseline = 'middle';
            ctx.fillStyle = stone === 'B' ? '#fff' : '#000';
            // Larger font size for better readability
            ctx.font = `bold ${Math.max(11, layout.gridSize * 0.38)}px ${digitFont}sans-serif`;
            // Center the text on the stone consistently for all moves
            ctx.fillText(String(moveNumbers[y][x]), pos.x, pos.y);
            ctx.restore();
          }
        }
      }
    }

    let markerMove = lastMove;
    let markerPlayer = lastPlayer;

    // Draw try moves (semi-transparent stones for experimentation)
    if (tryMoves && tryMoves.length > 0) {
      let tryPlayer: 'B' | 'W' = lastPlayer === 'B' ? 'W' : 'B';
      if (currentMove === 0) tryPlayer = 'B';

      const tryOccupied = new Set<string>();
      for (let i = 0; i < tryMoves.length; i++) {
        const coords = parseMove(tryMoves[i]);
        if (coords) {
          const [x, y] = coords;
          if (x >= 0 && x < boardSize && y >= 0 && y < boardSize && !board[y][x] && !tryOccupied.has(`${x},${y}`)) {
            drawPvStone(ctx, layout, x, y, boardSize, tryPlayer, i + 1, blackImg, whiteImg, stoneStyle, digitFont);
            tryOccupied.add(`${x},${y}`);
            markerMove = coords;
            markerPlayer = tryPlayer;
          }
        }
        tryPlayer = tryPlayer === 'B' ? 'W' : 'B';
      }
    }

    // Draw last move marker (always show, even with move numbers)
    if (markerMove) {
      const [x, y] = markerMove;
      drawLastMoveMarker(ctx, layout, x, y, boardSize, markerPlayer);
    }

    // 摆谱: pulsing markers for stones the user must physically remove (提子).
    if (capturedPositions && capturedPositions.length > 0) {
      const pulse = 0.55 + 0.45 * Math.abs(Math.sin(time * 3));
      for (const p of capturedPositions) {
        if (p.x < 0 || p.x >= boardSize || p.y < 0 || p.y >= boardSize) continue;
        const { x: cx, y: cy } = gridToCanvas(layout, p.x, p.y, boardSize);
        const r = layout.gridSize * 0.5;
        ctx.save();
        ctx.globalAlpha = pulse;
        ctx.beginPath();
        ctx.arc(cx, cy, r, 0, Math.PI * 2);
        ctx.fillStyle = '#2f6fff'; // remove = blue (matches LED 提子 color)
        ctx.fill();
        ctx.lineWidth = Math.max(2, layout.gridSize * 0.08);
        ctx.strokeStyle = '#cfe0ff';
        ctx.stroke();
        ctx.restore();
      }
    }

    // 摆谱: pulsing ring + ghost on the next point to place (the most salient cue).
    // Color matches the LED: black→red, white→green.
    if (nextMovePoint) {
      const { x, y, color } = nextMovePoint;
      if (x >= 0 && x < boardSize && y >= 0 && y < boardSize) {
        const { x: cx, y: cy } = gridToCanvas(layout, x, y, boardSize);
        const pulse = 0.5 + 0.5 * Math.abs(Math.sin(time * 3));
        const ringColor = color === 'B' ? '#ff3b30' : '#34c759';
        const stoneSize = layout.gridSize * 0.505;
        // ghost of the stone to be placed
        ctx.save();
        ctx.globalAlpha = 0.45;
        const img = stoneImage(color, x, y, boardSize, color === 'B' ? blackImg : whiteImg, stoneStyle);
        if (img) {
          drawStoneSprite(ctx, img, cx, cy, stoneSize, boardSize, x, y);
        } else {
          ctx.beginPath();
          ctx.arc(cx, cy, stoneSize * 0.95, 0, Math.PI * 2);
          ctx.fillStyle = color === 'B' ? '#000' : '#fff';
          ctx.fill();
        }
        ctx.restore();
        // pulsing ring
        ctx.save();
        ctx.globalAlpha = pulse;
        ctx.beginPath();
        ctx.arc(cx, cy, layout.gridSize * 0.62, 0, Math.PI * 2);
        ctx.lineWidth = Math.max(3, layout.gridSize * 0.12);
        ctx.strokeStyle = ringColor;
        ctx.stroke();
        ctx.restore();
      }
    }

    // Draw AI move markers (colored circles on empty intersections)
    if (showAiMarkers && rankedCandidates && !pvMoves) {
      for (const { coords: [x, y], rank } of rankedCandidates) {
        if (board[y][x]) continue;
        const pos = gridToCanvas(layout, x, y, boardSize);
        drawRankedCandidate(ctx, pos.x, pos.y, layout.gridSize, rank, digitFont);
      }
    } else if (showAiMarkers && aiMarkers && aiMarkers.length > 0 && !pvMoves) {
      // Only show AI markers when not hovering on PV (PV takes precedence)
      const markersToShow = aiMarkers.slice(0, aiMarkerLimit);
      for (const marker of markersToShow) {
        const coords = parseMove(marker.move);
        if (coords) {
          const [x, y] = coords;
          // Only draw on empty intersections
          if (x >= 0 && x < boardSize && y >= 0 && y < boardSize && !board[y][x]) {
            drawAiMoveMarker(ctx, layout, x, y, boardSize, marker.rank, marker.winrate, marker.visits, time, digitFont);
          }
        }
      }
    }

    // Draw PV (principal variation) stones if hovering
    if (pvMoves && pvMoves.length > 0) {
      // Determine the starting player for PV moves (opposite of last player)
      let pvPlayer: 'B' | 'W' = nextColor ?? (currentMove === 0 ? 'B' : lastPlayer === 'B' ? 'W' : 'B');

      // Track positions already used by PV stones
      const pvOccupied = new Set<string>();
      let displayNumber = 1;

      for (let i = 0; i < pvMoves.length; i++) {
        const coords = parseMove(pvMoves[i]);
        if (coords) {
          const [x, y] = coords;
          const posKey = `${x},${y}`;
          // Only draw if position is empty (not occupied by real stones or previous PV stones)
          if (x >= 0 && x < boardSize && y >= 0 && y < boardSize && !board[y][x] && !pvOccupied.has(posKey)) {
            drawPvStone(ctx, layout, x, y, boardSize, pvPlayer, displayNumber, blackImg, whiteImg, stoneStyle, digitFont);
            pvOccupied.add(posKey);
            displayNumber++;
          }
        }
        // Alternate colors for each move in the sequence
        pvPlayer = pvPlayer === 'B' ? 'W' : 'B';
      }
    }

    // Draw hover ghost stone preview
    if (hoverPosRef.current && onIntersectionClick) {
      const { x: hx, y: hy } = hoverPosRef.current;
      if (hx >= 0 && hx < boardSize && hy >= 0 && hy < boardSize && !board[hy][hx]) {
        // Determine ghost color: use nextColor prop, or infer from lastPlayer
        const ghostColor = nextColor ?? (lastPlayer === 'B' ? 'W' : 'B');
        const { x: cx, y: cy } = gridToCanvas(layout, hx, hy, boardSize);
        const stoneSize = layout.gridSize * 0.505;
        ctx.save();
        ctx.globalAlpha = 0.5;
        const img = stoneImage(ghostColor, hx, hy, boardSize, ghostColor === 'B' ? blackImg : whiteImg, stoneStyle);
        if (img) {
          drawStoneSprite(ctx, img, cx, cy, stoneSize, boardSize, hx, hy);
        } else {
          ctx.beginPath();
          ctx.arc(cx, cy, stoneSize * 0.95, 0, Math.PI * 2);
          ctx.fillStyle = ghostColor === 'B' ? '#000' : '#fff';
          ctx.fill();
          if (ghostColor === 'W') {
            ctx.strokeStyle = '#000';
            ctx.lineWidth = 1;
            ctx.stroke();
          }
        }
        ctx.restore();
      }
    }
  };

  // Render on state change; animate only when AI markers need pulsing
  useEffect(() => {
    renderBoard();

    const needsAnimation =
      (showAiMarkers && !rankedCandidates && aiMarkers && aiMarkers.length > 0) ||
      !!nextMovePoint ||
      (!!capturedPositions && capturedPositions.length > 0);
    if (needsAnimation) {
      const interval = setInterval(renderBoard, 100); // ~10fps for pulse
      return () => clearInterval(interval);
    }
  }, [moves, stoneColors, currentMove, boardSize, canvasSize, imagesLoaded, assetsVersion, boardStyle, stoneStyle, showCoordinates, pvMoves, aiMarkers, rankedCandidates, aiMarkerLimit, showAiMarkers, showMoveNumbers, showTerritory, ownership, tryMoves, nextColor, nextMovePoint, capturedPositions, digitFont]);

  // Convert grid coordinates to move notation (e.g., Q16)
  const coordsToMove = (x: number, y: number): string => {
    const letters = 'ABCDEFGHJKLMNOPQRSTUVWXYZ'; // Skip I
    const col = letters[x];
    const row = y + 1;
    return `${col}${row}`;
  };

  // Handle mouse move for hover ghost stone
  const handleMouseMove = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current;
    if (!canvas || !onIntersectionClick) return;

    const rect = canvas.getBoundingClientRect();
    const scaleX = canvasSize / rect.width;
    const scaleY = canvasSize / rect.height;
    const mx = (e.clientX - rect.left) * scaleX;
    const my = (e.clientY - rect.top) * scaleY;

    const layout = calculateBoardLayout(canvasSize, canvasSize, boardSize, shellDrawsCoordinates);
    const gridPos = canvasToGrid(layout, mx, my, boardSize);
    if (gridPos) {
      hoverPosRef.current = gridPos;
    } else {
      hoverPosRef.current = null;
    }
    renderBoard();
  };

  const handleMouseLeave = () => {
    hoverPosRef.current = null;
    renderBoard();
  };

  // Handle click
  const handleClick = (e: React.MouseEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current;
    if (!canvas) return;

    const rect = canvas.getBoundingClientRect();
    const scaleX = canvasSize / rect.width;
    const scaleY = canvasSize / rect.height;

    const clickX = (e.clientX - rect.left) * scaleX;
    const clickY = (e.clientY - rect.top) * scaleY;

    const layout = calculateBoardLayout(canvasSize, canvasSize, boardSize, shellDrawsCoordinates);
    const gridPos = canvasToGrid(layout, clickX, clickY, boardSize);

    if (gridPos) {
      // Handle try move mode
      if (onTryMove) {
        const { board } = buildBoardState();
        if (board[gridPos.y][gridPos.x] || tryMoves?.some((trial) => {
          const coords = parseMove(trial);
          return coords?.[0] === gridPos.x && coords[1] === gridPos.y;
        })) return;
        const move = coordsToMove(gridPos.x, gridPos.y);
        onTryMove(move);
        return;
      }

      // Regular intersection click
      if (onIntersectionClick) {
        if (rejectOccupiedIntersections && buildBoardState().board[gridPos.y][gridPos.x]) return;
        onIntersectionClick(gridPos.x, gridPos.y);
      }
    }
  };

  return (
    <Box
      ref={containerRef}
      sx={{
        width: '100%',
        height: '100%',
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        minHeight: minContainerHeight,
        padding: showCoordinates ? '4px' : 0,
      }}
    >
      <canvas
        ref={canvasRef}
        width={canvasSize}
        height={canvasSize}
        onClick={handleClick}
        onMouseMove={handleMouseMove}
        onMouseLeave={handleMouseLeave}
        style={{
          maxWidth: '100%',
          maxHeight: '100%',
          borderRadius: '4px',
          boxShadow: '0 8px 32px rgba(0, 0, 0, 0.4), 0 0 80px rgba(212, 165, 116, 0.05)',
          cursor: onIntersectionClick ? 'pointer' : 'default',
        }}
      />
    </Box>
  );
}
