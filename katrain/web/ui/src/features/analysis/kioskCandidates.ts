import type { AnalysisCandidate, GameState, HintMove } from '../../api';
import type { TopMove } from '../../types/live';
import { buildReplayBoardState } from '../../utils/goReplay';
import { reportCandidates, type ReportCandidate } from './reportCandidates';

export const KIOSK_HINT_PALETTE = [
  { fill: '#FF0000', text: '#101010' },
  { fill: '#F79B3A', text: '#101010' },
  { fill: '#F4D34D', text: '#101010' },
  { fill: '#00FF00', text: '#101010' },
  { fill: '#65E6E1', text: '#101010' },
  { fill: '#285CB0', text: '#FFFFFF' },
  { fill: '#BD93F7', text: '#101010' },
] as const;
export const KIOSK_HINT_LIMIT = KIOSK_HINT_PALETTE.length;

const GTP_COLUMNS = 'ABCDEFGHJKLMNOPQRSTUVWXYZ';
type BoardSize = readonly [number, number];
type Point = [number, number];
export interface RankedCandidatePoint {
  move: string;
  rank: number;
  coords: Point;
  vision_rc: Point;
}
export interface KioskHintCandidate extends RankedCandidatePoint {
  recommendation: number | null;
  winrate: number | null;
  score_lead: number | null;
}
export interface KioskReportCandidate extends ReportCandidate {
  rank?: number;
}

function rankCandidates<T extends { move: string }>(
  candidates: readonly T[], [width, height]: BoardSize, occupied: (x: number, y: number) => boolean,
): Array<T & RankedCandidatePoint> {
  const seen = new Set<string>();
  const ranked: Array<T & RankedCandidatePoint> = [];
  for (const candidate of candidates) {
    const move = candidate.move?.toUpperCase();
    if (!move) continue;
    const match = /^([A-HJ-Z])([1-9][0-9]*)$/.exec(move);
    if (!match || seen.has(move)) continue;
    const x = GTP_COLUMNS.indexOf(match[1]);
    const y = Number(match[2]) - 1;
    if (x >= width || y >= height || occupied(x, y)) continue;
    seen.add(move);
    ranked.push({ ...candidate, move, rank: ranked.length + 1, coords: [x, y], vision_rc: [height - 1 - y, x] });
    if (ranked.length === KIOSK_HINT_LIMIT) break;
  }
  return ranked;
}

function finite(value: number | null | undefined): number | null {
  return value != null && Number.isFinite(value) ? value : null;
}

type KataGoMove = Pick<KioskHintCandidate, 'move' | 'winrate' | 'score_lead'> & { recommendation?: number | null };
export function kataGoKioskCandidates(candidates: readonly KataGoMove[], state: GameState): KioskHintCandidate[] {
  const occupied = new Set(state.stones.map(([, coords]) => coords?.join(',')));
  return rankCandidates(candidates, state.board_size, (x, y) => occupied.has(`${x},${y}`)).map(candidate => {
    const winrate = finite(candidate.winrate);
    const scoreLead = finite(candidate.score_lead);
    return { ...candidate, recommendation: finite(candidate.recommendation),
      winrate: winrate == null || state.player_to_move !== 'W' ? winrate : 1 - winrate,
      score_lead: scoreLead == null || state.player_to_move !== 'W' ? scoreLead : -scoreLead };
  });
}

export function legacyKioskCandidates(moves: readonly HintMove[], state: GameState): KioskHintCandidate[] {
  return kataGoKioskCandidates(moves.map(move => ({ ...move, move: move.gtp })), state);
}

export function platformKioskCandidates(candidates: readonly AnalysisCandidate[], state: GameState): KioskHintCandidate[] {
  const occupied = new Set(state.stones.map(([, coords]) => coords?.join(',')));
  return rankCandidates(candidates.flatMap(candidate => {
    const { col, row, prob, winrate, delta, missing_metrics } = candidate;
    if (!Number.isInteger(col) || !Number.isInteger(row) || !GTP_COLUMNS[col] || row < 0) return [];
    return [{ move: `${GTP_COLUMNS[col]}${row + 1}`, recommendation: missing_metrics?.includes('prob') ? null : finite(prob),
      winrate: missing_metrics?.includes('winrate') ? null : finite(winrate),
      score_lead: missing_metrics?.includes('delta') ? null : finite(delta) }];
  }), state.board_size, (x, y) => occupied.has(`${x},${y}`));
}

export function kioskReportCandidates(
  candidates: readonly TopMove[], actualMove: string | null | undefined,
  position: { moves: string[]; cursor: number; boardSize: number; colors?: ('B' | 'W')[]; setupCount?: number },
): { ranked: RankedCandidatePoint[]; rows: KioskReportCandidate[] } {
  const { moves, cursor, boardSize, colors, setupCount } = position;
  if (!candidates.length && !actualMove) return { ranked: [], rows: [] };
  const { board } = buildReplayBoardState(moves, cursor, boardSize, colors, setupCount);
  const savedRows = reportCandidates(candidates, actualMove, candidates.length);
  const ranked = rankCandidates(savedRows.slice(0, candidates.length), [boardSize, boardSize], (x, y) => !!board[y][x]);
  const pass = savedRows.slice(0, KIOSK_HINT_LIMIT).find(row => row.move?.toLowerCase() === 'pass');
  const actual = savedRows.find(row => row.isActualMove);
  const unranked = [pass];
  if (actual !== pass && !ranked.some(row => row.isActualMove)) unranked.push(actual);
  return { ranked, rows: [...ranked, ...unranked.filter(row => row !== undefined)] };
}
