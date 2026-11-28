import { KIOSK_HINT_PALETTE } from '../../features/analysis/kioskCandidates';

export function drawRankedCandidate(ctx: CanvasRenderingContext2D, x: number, y: number, gridSize: number, rank: number, digitFont: string) {
  const color = KIOSK_HINT_PALETTE[rank - 1];
  if (!color) return;
  ctx.save();
  ctx.beginPath();
  ctx.arc(x, y, gridSize * 0.42, 0, Math.PI * 2);
  ctx.fillStyle = color.fill;
  ctx.fill();
  ctx.fillStyle = color.text;
  ctx.font = `600 ${Math.max(10, gridSize * 0.57)}px ${digitFont}"SmartBox Sans", serif`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(String(rank), x, y);
  ctx.restore();
}
