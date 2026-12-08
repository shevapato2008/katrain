// Pure phase machine for physical-board tsumego (kiosk). No IO — reduce() maps
// (state, event) to (state, declarative commands); usePhysicalTsumego executes them.
//
// Vision alternates between two modes: "converge to target board" (setup semantics —
// clearing, initial layout, mirroring screen state, wrong-move removal, try-exit
// restore) and "watch for one new stone" (move detection, explicitly armed ONLY in
// phase 'ready').
//
// Coordinates: vision row 0 = top (all boards here are vision-coord matrices).

import type { LedColor } from '../../api/ledApi';
import type { MoveResult } from '../../hooks/useTsumegoProblem';
import type { VoiceName } from './useVoice';

export type PhysicalPhase =
  | 'off'
  | 'clearing'       // converge to empty board (problem entry)
  | 'setup'          // converge to initial position (black stage, then white)
  | 'ready'          // user's turn — move detection armed
  | 'replying'       // waiting for screen to settle, then converge physical board to it
  | 'removing'       // wrong move — converge back to pre-move board, then undo screen
  | 'restoring'      // try-mode exit — converge physical board back to screen board
  | 'solved'         // celebration
  | 'clearing_next'; // auto-advance: converge to empty, then navigate

export type SetupStage = 'black' | 'white' | null;
export interface LedPoint { row: number; col: number; color: LedColor }

export type Command =
  | { kind: 'setupMode'; board: number[][] }
  | { kind: 'expectedBoard'; board: number[][] }
  | { kind: 'armMoves'; armed: boolean }
  | { kind: 'ledPoints'; points: LedPoint[] }
  | { kind: 'ledClear' }
  | { kind: 'speak'; name: VoiceName }
  | { kind: 'undoFailed' }   // executor: opts.undo() — restores pre-failure snapshot (Task 8)
  | { kind: 'celebrate' }    // executor: abortable white double-flash, then CELEBRATION_DONE
  | { kind: 'advance' };     // executor: opts.onAdvance() — navigate to next problem

export interface MachineState {
  phase: PhysicalPhase;
  stage: SetupStage;
  targetBoard: number[][] | null; // current vision setup target
  missing: Array<[number, number]>; // raw backend scope (full target)
  extra: Array<[number, number, number]>;
  stageMatched: number; // stage-scoped numbers for BoardSetupGuide (evaluation差异见评审 C10)
  stageTotal: number;
  pendingReply: { player: 'B' | 'W'; coords: [number, number] } | null;
  preMoveBoard: number[][] | null; // board before an incorrect move
}

export type MachineEvent =
  | { type: 'RESET'; board: number[][] }
  | { type: 'ENABLE'; emptyBoard: number[][] }
  | { type: 'SETUP_PROGRESS'; missing: Array<[number, number]>; extra: Array<[number, number, number]> }
  | { type: 'SETUP_COMPLETE'; screenBoard: number[][] }
  | { type: 'MOVE_APPLIED'; result: MoveResult | null; preBoard: number[][]; wrongPoint?: [number, number] }
  | { type: 'BOARD_SETTLED'; board: number[][] }
  | { type: 'SOLVED' }
  | { type: 'CELEBRATION_DONE'; autoAdvance: boolean; emptyBoard: number[][] }
  | { type: 'TRY_EXIT'; board: number[][] };

export const initialState: MachineState = {
  phase: 'off',
  stage: null,
  targetBoard: null,
  missing: [],
  extra: [],
  stageMatched: 0,
  stageTotal: 0,
  pendingReply: null,
  preMoveBoard: null,
};

const countColor = (board: number[][], color: number) =>
  board.reduce((n, row) => n + row.reduce((m, v) => m + (v === color ? 1 : 0), 0), 0);

const stoneColorAt = (board: number[][] | null, r: number, c: number): LedColor =>
  board?.[r]?.[c] === 2 ? 'white' : 'black';

// Extra/wrong stones get a bright-WHITE FLASH ('flash'), not solid blue: the LED sits directly
// under the offending stone, so a static colour is fully occluded. White is the brightest output
// and the blink (driven in usePhysicalTsumego) leaks around the stone's base + catches the eye.
const flashes = (extra: Array<[number, number, number]>): LedPoint[] =>
  extra.map(([row, col]) => ({ row, col, color: 'flash' as LedColor }));

// While converging: still-to-place points in their target stone color, extras as white flash.
const convergenceLeds = (state: MachineState, missing: Array<[number, number]>, extra: Array<[number, number, number]>): LedPoint[] => [
  ...missing.map(([row, col]) => ({ row, col, color: stoneColorAt(state.targetBoard, row, col) })),
  ...flashes(extra),
];

const toReady = (state: MachineState, board: number[][]): { state: MachineState; commands: Command[] } => ({
  state: { ...state, phase: 'ready', stage: null, missing: [], extra: [], pendingReply: null },
  commands: [
    { kind: 'ledClear' },
    { kind: 'expectedBoard', board },
    { kind: 'armMoves', armed: true },
  ],
});

export function reduce(state: MachineState, evt: MachineEvent): { state: MachineState; commands: Command[] } {
  switch (evt.type) {
    case 'RESET':
      return {
        state: { ...initialState, phase: 'restoring', targetBoard: evt.board },
        commands: [{ kind: 'ledClear' }, { kind: 'armMoves', armed: false }, { kind: 'setupMode', board: evt.board }],
      };

    case 'ENABLE':
      return {
        state: { ...initialState, phase: 'clearing', targetBoard: evt.emptyBoard },
        commands: [
          { kind: 'ledClear' },
          { kind: 'armMoves', armed: false },
          { kind: 'speak', name: 'clear_board' },
          { kind: 'setupMode', board: evt.emptyBoard },
        ],
      };

    case 'SETUP_PROGRESS': {
      const { missing, extra } = evt;
      const base = { ...state, missing, extra };
      switch (state.phase) {
        case 'clearing':
        case 'clearing_next':
          return { state: base, commands: [{ kind: 'ledPoints', points: flashes(extra) }] };
        case 'removing':
        case 'restoring':
        case 'replying':
          // Guide both directions: put back what's missing (target color), take off extras (white flash).
          return { state: base, commands: [{ kind: 'ledPoints', points: convergenceLeds(state, missing, extra) }] };
        case 'setup': {
          const target = state.targetBoard!;
          const missingBlack = missing.filter(([r, c]) => target[r][c] === 1);
          const missingWhite = missing.filter(([r, c]) => target[r][c] === 2);
          // Sticky stage: advance black→white but never regress. A hand reaching in to place a
          // white stone routinely occludes an already-placed black one, so vision briefly reports
          // that black as missing; recomputing the stage from missingBlack.length would flip back
          // to 'black' and extinguish every green (white) LED until the hand leaves (the reported
          // green-LED flicker). Once we've reached white, stay there so white guidance is stable.
          const wantStage: SetupStage = missingBlack.length > 0 ? 'black' : 'white';
          const nextStage: SetupStage = state.stage === 'white' ? 'white' : wantStage;
          const active = nextStage === 'black' ? missingBlack : missingWhite;
          const stageTotal = countColor(target, nextStage === 'black' ? 1 : 2);
          const commands: Command[] = [];
          if (state.stage === 'black' && nextStage === 'white') commands.push({ kind: 'speak', name: 'place_white' });
          commands.push({
            kind: 'ledPoints',
            points: [
              ...active.map(([row, col]) => ({ row, col, color: nextStage as LedColor })),
              // In white stage still surface any genuinely-missing black as a SECONDARY red cue (so
              // a black removed after staging is re-guided) — it never replaces the green LEDs, and
              // under occlusion it lands on the hand-covered spot (harmless) instead of killing green.
              ...(nextStage === 'white'
                ? missingBlack.map(([row, col]) => ({ row, col, color: 'black' as LedColor }))
                : []),
              ...flashes(extra),
            ],
          });
          return {
            state: { ...base, stage: nextStage, stageTotal, stageMatched: stageTotal - active.length },
            commands,
          };
        }
        default:
          return { state: base, commands: [] };
      }
    }

    case 'SETUP_COMPLETE': {
      switch (state.phase) {
        case 'clearing': {
          const target = evt.screenBoard;
          const stage: SetupStage = countColor(target, 1) > 0 ? 'black' : 'white';
          return {
            state: {
              ...state, phase: 'setup', stage, targetBoard: target,
              missing: [], extra: [], stageMatched: 0,
              stageTotal: countColor(target, stage === 'black' ? 1 : 2),
            },
            commands: [
              { kind: 'speak', name: stage === 'black' ? 'place_black' : 'place_white' },
              { kind: 'setupMode', board: target },
            ],
          };
        }
        case 'setup': {
          const r = toReady(state, evt.screenBoard);
          return { ...r, commands: [{ kind: 'speak', name: 'setup_done' }, ...r.commands] };
        }
        case 'replying':
        case 'restoring':
          return toReady(state, evt.screenBoard);
        case 'removing': {
          // Physical board is back at pre-move state; NOW restore the screen (undo snapshot)
          // and rebase on preMoveBoard (screenBoard still contains the wrong stone here).
          const board = state.preMoveBoard ?? evt.screenBoard;
          const r = toReady({ ...state, preMoveBoard: null }, board);
          return { ...r, commands: [{ kind: 'undoFailed' }, ...r.commands] };
        }
        case 'clearing_next':
          return { state: { ...state, missing: [], extra: [] }, commands: [{ kind: 'advance' }] };
        default:
          return { state, commands: [] };
      }
    }

    case 'MOVE_APPLIED': {
      if (state.phase !== 'ready' || !evt.result) return { state, commands: [] };
      const { result, preBoard, wrongPoint } = evt;
      if (result.type === 'incorrect') {
        const commands: Command[] = [
          { kind: 'armMoves', armed: false },
          { kind: 'speak', name: 'wrong_remove' },
          { kind: 'setupMode', board: preBoard },
        ];
        if (wrongPoint) {
          const [row, col] = wrongPoint;
          const boardSize = preBoard.length;
          if (
            Number.isInteger(row)
            && Number.isInteger(col)
            && row >= 0
            && row < boardSize
            && col >= 0
            && col < (preBoard[row]?.length ?? boardSize)
          ) {
            commands.push({ kind: 'ledPoints', points: [{ row, col, color: 'flash' }] });
          }
        }
        return {
          state: { ...state, phase: 'removing', preMoveBoard: preBoard, targetBoard: preBoard },
          commands,
        };
      }
      if (result.type === 'solved') {
        return {
          state: { ...state, phase: 'solved' },
          commands: [
            { kind: 'armMoves', armed: false },
            { kind: 'ledClear' },
            { kind: 'speak', name: 'correct' },
            { kind: 'celebrate' },
          ],
        };
      }
      // 'correct' (and defensive 'continue'): wait for the screen to settle, then converge.
      const commands: Command[] = [{ kind: 'armMoves', armed: false }];
      if ((result.captured ?? 0) > 0) commands.push({ kind: 'speak', name: 'capture_remove' });
      return {
        state: { ...state, phase: 'replying', pendingReply: result.scheduledReply ?? null },
        commands,
      };
    }

    case 'BOARD_SETTLED': {
      if (state.phase !== 'replying') return { state, commands: [] };
      const commands: Command[] = [{ kind: 'setupMode', board: evt.board }];
      const reply = state.pendingReply;
      if (reply) {
        const [x, y] = reply.coords;
        const boardSize = evt.board.length;
        if (Number.isInteger(x) && Number.isInteger(y) && x >= 0 && x < boardSize && y >= 0 && y < boardSize) {
          commands.push({
            kind: 'ledPoints',
            points: [{ row: boardSize - 1 - y, col: x, color: reply.player === 'B' ? 'black' : 'white' }],
          });
        }
      }
      return {
        state: { ...state, targetBoard: evt.board, pendingReply: null },
        commands,
      };
    }

    case 'SOLVED':
      if (state.phase === 'off' || state.phase === 'solved') return { state, commands: [] };
      // May arrive from 'replying' when the AI reply completes the solution — celebrate
      // now; the physical board catches up during the next clearing (v1 simplification).
      return {
        state: { ...state, phase: 'solved', pendingReply: null },
        commands: [
          { kind: 'armMoves', armed: false },
          { kind: 'ledClear' },
          { kind: 'speak', name: 'correct' },
          { kind: 'celebrate' },
        ],
      };

    case 'CELEBRATION_DONE':
      if (state.phase !== 'solved' || !evt.autoAdvance) return { state, commands: [] };
      return {
        state: { ...state, phase: 'clearing_next', targetBoard: evt.emptyBoard },
        commands: [{ kind: 'speak', name: 'clear_board' }, { kind: 'setupMode', board: evt.emptyBoard }],
      };

    case 'TRY_EXIT':
      if (state.phase === 'off') return { state, commands: [] };
      return {
        state: { ...state, phase: 'restoring', targetBoard: evt.board, pendingReply: null },
        commands: [{ kind: 'armMoves', armed: false }, { kind: 'setupMode', board: evt.board }],
      };

    default:
      return { state, commands: [] };
  }
}
