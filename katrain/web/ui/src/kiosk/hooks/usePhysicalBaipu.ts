import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { API } from '../../api';
import { LedAPI } from '../../api/ledApi';
import type { BaipuStep } from '../../api/baipuApi';
import type { VisionSyncEvent } from './useVisionSync';
import { initialState, reduce, type BaipuMachineState, type BaipuPhase, type Board, type Command,
  type LedPoint, type MachineEvent, type NextStone, type SetupReason, type TransactionStage, type PhysicalTransaction } from './physicalBaipuMachine';
export type { BaipuPhase, NextStone, SetupReason, LedPoint } from './physicalBaipuMachine';
const BLINK_MS = 450;
const STUCK_MS = 10_000;
export interface PhysicalBaipuOptions {
  enabled: boolean; visionConnected: boolean; syncEvents: VisionSyncEvent[];
  /** Optional synchronous WS subscriber to bypass parent page re-renders per event. */
  subscribeVisionEvents?: (listener: (event: VisionSyncEvent) => void) => () => void;
  /** Account/source generation; changing it invalidates pending device IO. */
  identity?: string;
  /** Explicit reconciliation boundary for undo or a resolved history choice at the same cursor. */
  revision?: number;
  k: number; board: Board; step?: BaipuStep; next: NextStone | null;
  /** Optional lookahead for `steps[k + 1]` so simple placements fast-advance without waiting for React re-render. */
  nextStep?: BaipuStep;
  paused: boolean; hintLeds: LedPoint[]; hintBlink?: boolean; onMatched: () => void;
}
export interface PhysicalBaipuState {
  phase: BaipuPhase; reason: SetupReason | null; stage: TransactionStage | null; target: Board | null;
  missing: Array<[number, number]>; extra: Array<[number, number, number]>; wrong: [number, number] | null;
  stuck: boolean; ledOk: boolean; relight: () => void; recheck: () => void;
}
function boardsEqual(a: Board, b: Board): boolean {
  if (a === b) return true;
  if (a.length !== b.length) return false;
  for (let r = 0; r < a.length; r += 1) {
    const ar = a[r];
    const br = b[r];
    if (ar.length !== br.length) return false;
    for (let c = 0; c < ar.length; c += 1) {
      if (ar[c] !== br[c]) return false;
    }
  }
  return true;
}

function stepNextStone(step?: BaipuStep): NextStone | null {
  const req = step ? (step.requires_placement ?? (step.kind !== 'pass' && step.kind !== 'clear')) : false;
  if (!req || !step || step.row == null || step.col == null || !step.color) return null;
  return { row: step.row, col: step.col, color: step.color === 'B' ? 1 : 2 };
}

function transactionFor(o: PhysicalBaipuOptions): PhysicalTransaction {
  const step = o.step;
  const preRemoved = step?.pre_removed ?? [];
  const postRemoved = step?.removed ?? [];
  const cleared = o.board.map(row => [...row]);
  for (const p of preRemoved) cleared[p.row][p.col] = 0;
  const placed = cleared.map(row => [...row]);
  // Recorded assignment also applies to same-color repetitions.
  if (step?.row != null && step.col != null && step.color) placed[step.row][step.col] = step.color === 'B' ? 1 : 2;
  else if (!step && o.next) placed[o.next.row][o.next.col] = o.next.color;
  const final = placed.map(row => [...row]);
  for (const p of postRemoved) final[p.row][p.col] = 0;
  return { before: o.board, cleared, placed, final, next: o.next, preRemoved, postRemoved,
    requiresPlacement: step ? step.requires_placement ?? (step.kind !== 'pass' && step.kind !== 'clear') : !!o.next };
}
export function usePhysicalBaipu(opts: PhysicalBaipuOptions): PhysicalBaipuState {
  const { enabled, visionConnected, syncEvents, subscribeVisionEvents, paused, hintLeds, hintBlink, k, board, step, identity, revision } = opts;
  const optsRef = useRef(opts); optsRef.current = opts;
  const machineRef = useRef<BaipuMachineState>(initialState);
  const [ui, setUi] = useState(initialState);
  const [ledOk, setLedOk] = useState(true), [stuck, setStuck] = useState(false);
  const sessionRef = useRef(crypto.randomUUID()), serialRef = useRef(0);
  const activeRef = useRef(false), genRef = useRef(0), processedRef = useRef(-1);
  const queueRef = useRef<Promise<void>>(Promise.resolve());
  const ledTailRef = useRef<Promise<void>>(Promise.resolve());
  const ledGenRef = useRef(0);
  const blinkLedGenRef = useRef(0);
  const previousRef = useRef<{ key: string; k: number } | null>(null);
  const prevPaused = useRef(paused);
  const optimisticRef = useRef<{ expectedK: number; board: Board; step?: BaipuStep; revision?: number } | null>(null);
  const optimisticJustPlacedRef = useRef<NextStone | null>(null);
  const relightTimer = useRef<number | undefined>(undefined);
  const steadyRef = useRef<LedPoint[]>([]), blinkRef = useRef<LedPoint[]>([]);
  const blinkOn = useRef(true), lastLedKey = useRef('');
  const dispatchRef = useRef<(e: MachineEvent) => void>(() => {});

  const enqueueLed = useCallback((ledGen: number, fn: () => Promise<void>, requireActive = true) => {
    const gen = genRef.current;
    const next = ledTailRef.current.then(async () => {
      if (ledGen !== ledGenRef.current) return;
      if (requireActive && (!activeRef.current || gen !== genRef.current)) return;
      await fn();
    });
    ledTailRef.current = next.catch(() => {});
    return next;
  }, []);
  const renderLeds = useCallback((ledGen: number) => {
    const gen = genRef.current;
    return enqueueLed(ledGen, async () => {
      const pts = blinkOn.current ? [...steadyRef.current, ...blinkRef.current] : steadyRef.current;
      const key = JSON.stringify(pts);
      if (key === lastLedKey.current) return;
      lastLedKey.current = key;
      try {
        const r = await (pts.length ? LedAPI.points(pts) : LedAPI.clear());
        if (activeRef.current && gen === genRef.current && ledGen === ledGenRef.current) {
          setLedOk(r.connected);
        }
      } catch {
        if (activeRef.current && gen === genRef.current && ledGen === ledGenRef.current) {
          setLedOk(false);
        }
      }
    });
  }, [enqueueLed]);
  const setLeds = useCallback((steady: LedPoint[], blink: LedPoint[]) => {
    ledGenRef.current += 1;
    const ledGen = ledGenRef.current;
    blinkLedGenRef.current = blink.length ? ledGen : 0;
    steadyRef.current = steady;
    if (JSON.stringify(blinkRef.current) !== JSON.stringify(blink)) blinkOn.current = true;
    blinkRef.current = blink;
    return renderLeds(ledGen);
  }, [renderLeds]);
  const run = useCallback(async (cmd: Command) => {
    switch (cmd.kind) {
      case 'setupMode': await API.visionSetupMode(cmd.board, cmd.setupId); break;
      case 'expectedBoard': await API.visionExpectedBoard(cmd.board); break;
      case 'armMoves': await API.visionMoveDetection(cmd.armed); break;
      case 'pause': await API.visionPause(cmd.paused); break;
      case 'leds': return setLeds(cmd.steady, cmd.blink);
      case 'relightLater': {
        window.clearTimeout(relightTimer.current);
        const gen = genRef.current;
        relightTimer.current = window.setTimeout(() => { if (gen === genRef.current) dispatchRef.current({ type: 'RELIGHT' }); }, cmd.ms);
        break;
      }
      case 'matched': optsRef.current.onMatched(); break;
    }
  }, [setLeds]);
  const enqueue = useCallback((commands: Command[]) => {
    if (!commands.length) return;
    const hasLeds = commands.some(c => c.kind === 'leds');
    let expectedLedGen = hasLeds ? (ledGenRef.current += 1) : ledGenRef.current;
    const gen = genRef.current;
    // Fast-path: pure LED/timer commands (e.g. MOVE_PENDING glare clear + relight) bypass
    // vision `queueRef` so slow LED I/O can never block MOVE_CONFIRMED or cursor transitions.
    if (commands.every(c => c.kind === 'leds' || c.kind === 'relightLater')) {
      for (const cmd of commands) {
        if (!activeRef.current) return;
        if (cmd.kind === 'leds') {
          void setLeds(cmd.steady, cmd.blink);
        } else {
          window.clearTimeout(relightTimer.current);
          relightTimer.current = window.setTimeout(() => {
            if (activeRef.current && gen === genRef.current) dispatchRef.current({ type: 'RELIGHT' });
          }, cmd.ms);
        }
      }
      return;
    }
    queueRef.current = queueRef.current.then(async () => {
      for (let i = 0; i < commands.length; i += 1) {
        if (!activeRef.current || gen !== genRef.current) return;
        const cmd = commands[i];
        const next1 = commands[i + 1];
        const next2 = commands[i + 2];
        const next3 = commands[i + 3];
        if (
          typeof API.visionMonitorStep === 'function' &&
          cmd.kind === 'armMoves' && !cmd.armed &&
          next1?.kind === 'expectedBoard' &&
          next2?.kind === 'armMoves' && next2.armed &&
          next3?.kind === 'leds'
        ) {
          try {
            const ledStillCurrent = ledGenRef.current === expectedLedGen;
            await Promise.all([
              API.visionMonitorStep({ armed: true, expected_board: next1.board }),
              ...(ledStillCurrent ? [setLeds(next3.steady, next3.blink)] : []),
            ]);
            if (ledStillCurrent) expectedLedGen = ledGenRef.current;
          } catch { return; }
          i += 3;
          continue;
        }
        if (cmd.kind === 'leds') {
          if (ledGenRef.current !== expectedLedGen) continue;
          try {
            await run(cmd);
            expectedLedGen = ledGenRef.current;
          } catch { return; }
          continue;
        }
        try { await run(cmd); } catch { return; } // Do not arm or light guidance after a failed target update.
      }
    });
  }, [run, setLeds]);
  const dispatch = useCallback((e: MachineEvent) => {
    const previous = machineRef.current;
    if (e.type === 'MOVE_CONFIRMED') {
      const justPlaced = optimisticJustPlacedRef.current;
      if (
        justPlaced &&
        justPlaced.row === e.row &&
        justPlaced.col === e.col &&
        justPlaced.color === e.color &&
        previous.target?.[e.row]?.[e.col] === e.color
      ) {
        return;
      }
    }
    const result = reduce(previous, e);
    const hasMatched = result.commands.some(c => c.kind === 'matched');
    if (result.state.setupId !== previous.setupId || result.state.phase !== previous.phase || e.type === 'PAUSE') {
      window.clearTimeout(relightTimer.current);
    }

    if (hasMatched) {
      const o = optsRef.current;
      const completedTx = previous.transaction;
      const nextStep = o.nextStep;
      const nextStone = stepNextStone(nextStep);
      const canFastAdvance =
        activeRef.current &&
        !o.paused &&
        optimisticRef.current == null &&
        completedTx != null &&
        nextStep != null &&
        nextStone != null &&
        !(nextStep.pre_removed?.length);

      if (canFastAdvance) {
        const nextOpts: PhysicalBaipuOptions = {
          ...o,
          k: o.k + 1,
          board: completedTx.final,
          step: nextStep,
          next: nextStone,
        };
        const nextTx = transactionFor(nextOpts);
        genRef.current += 1;
        const nextRes = reduce(result.state, {
          type: 'START',
          id: `${sessionRef.current}:${genRef.current}:${++serialRef.current}:${nextOpts.k}`,
          transaction: nextTx,
          reason: 'entry',
          verified: true,
        });
        machineRef.current = nextRes.state;
        setUi(nextRes.state);
        optimisticRef.current = {
          expectedK: nextOpts.k,
          board: nextTx.before,
          step: nextStep,
          revision: o.revision,
        };
        optimisticJustPlacedRef.current = previous.next ? { ...previous.next } : null;
        enqueue(nextRes.commands);
        o.onMatched();
        return;
      }

      machineRef.current = result.state;
      setUi(result.state);
      optimisticJustPlacedRef.current = null;
      const rest = result.commands.filter(c => c.kind !== 'matched');
      enqueue(rest);
      optsRef.current.onMatched();
      return;
    }

    machineRef.current = result.state;
    setUi(result.state);
    enqueue(result.commands);
  }, [enqueue]);
  dispatchRef.current = dispatch;
  const key = useMemo(() => JSON.stringify([k, board, step, opts.next, revision]), [k, board, step, opts.next, revision]);
  const start = useCallback((reason: SetupReason, verified = false) => {
    const o = optsRef.current;
    dispatch({ type: 'START', id: `${sessionRef.current}:${genRef.current}:${++serialRef.current}:${o.k}`,
      transaction: transactionFor(o), reason, verified });
  }, [dispatch]);

  useEffect(() => {
    if (!enabled || !visionConnected) return;
    genRef.current += 1; ledGenRef.current += 1; activeRef.current = true;
    const o = optsRef.current;
    processedRef.current = o.syncEvents.at(-1)?.seq ?? processedRef.current;
    previousRef.current = { key, k: o.k }; prevPaused.current = o.paused;
    const gen = genRef.current;
    queueRef.current = queueRef.current.then(async () => { if (gen === genRef.current) await API.visionMonitor(true).catch(() => {}); });
    if (o.paused && !o.step && !o.next) {
      dispatch({ type: 'PAUSE', leds: o.hintLeds, blink: o.hintBlink });
    } else {
      start('entry');
      if (o.paused) dispatch({ type: 'PAUSE', leds: o.hintLeds, blink: o.hintBlink });
    }
    return () => {
      activeRef.current = false; genRef.current += 1; ledGenRef.current += 1;
      optimisticRef.current = null; optimisticJustPlacedRef.current = null;
      const cleanupLedGen = ledGenRef.current;
      window.clearTimeout(relightTimer.current);
      machineRef.current = initialState; setUi(initialState); setStuck(false);
      steadyRef.current = []; blinkRef.current = []; lastLedKey.current = '';
      queueRef.current = queueRef.current.then(async () => {
        await API.visionMoveDetection(false).catch(() => {});
        await API.visionPause(false).catch(() => {});
        await API.visionMonitor(false).catch(() => {});
      });
      void enqueueLed(cleanupLedGen, async () => {
        await LedAPI.clear().catch(() => {});
      }, false);
    };
    // Other values start a transaction below, without replacing the monitor lifecycle.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, visionConnected, identity]);

  // Reconcile cursor / pause boundaries before consuming this render's camera events.
  useEffect(() => {
    if (!activeRef.current) return;
    const opt = optimisticRef.current;
    if (opt) {
      optimisticRef.current = null;
      const matches =
        k === opt.expectedK &&
        !paused &&
        optsRef.current.step === opt.step &&
        optsRef.current.revision === opt.revision &&
        boardsEqual(board, opt.board);
      if (matches) {
        previousRef.current = { key, k };
        prevPaused.current = paused;
        return;
      }
    }
    const keyChanged = previousRef.current?.key !== key;
    const pauseChanged = paused !== prevPaused.current;
    if (keyChanged) {
      const prev = previousRef.current;
      const verified = !paused && !!prev && k === prev.k + 1 && machineRef.current.phase === 'advancing';
      previousRef.current = { key, k }; genRef.current += 1;
      optimisticJustPlacedRef.current = null;
      if (paused && !optsRef.current.step && !optsRef.current.next) {
        dispatch({ type: 'PAUSE', leds: optsRef.current.hintLeds, blink: optsRef.current.hintBlink });
        prevPaused.current = paused;
        return;
      }
      start(prev && k < prev.k ? 'undo' : 'entry', verified);
      if (paused) dispatch({ type: 'PAUSE', leds: optsRef.current.hintLeds, blink: optsRef.current.hintBlink });
      else if (pauseChanged) enqueue([{ kind: 'pause', paused: false }]);
      prevPaused.current = paused;
      return;
    }
    if (pauseChanged) {
      genRef.current += 1;
      if (paused) dispatch({ type: 'PAUSE', leds: optsRef.current.hintLeds, blink: optsRef.current.hintBlink });
      else dispatch({ type: 'RESUME' });
      prevPaused.current = paused;
    }
  }, [key, k, board, paused, start, dispatch, enqueue]);
  const handleVisionEvent = useCallback((event: VisionSyncEvent) => {
    if (event.seq <= processedRef.current) return;
    processedRef.current = event.seq;
    if (!activeRef.current || optsRef.current.paused) return;
    const d = event.data as { setup_id?: string; missing?: Array<[number, number]>; extra?: Array<[number, number, number]>; row?: number; col?: number; color?: number };
    switch (event.type) {
      case 'synced': optimisticJustPlacedRef.current = null; break;
      case 'setup_progress': if (d.setup_id) dispatch({ type: 'SETUP_PROGRESS', setupId: d.setup_id, missing: d.missing ?? [], extra: d.extra ?? [] }); break;
      case 'setup_complete': if (d.setup_id) { optimisticJustPlacedRef.current = null; dispatch({ type: 'SETUP_COMPLETE', setupId: d.setup_id }); } break;
      case 'move_confirmed': if (d.row != null && d.col != null && d.color != null) dispatch({ type: 'MOVE_CONFIRMED', row: d.row, col: d.col, color: d.color }); break;
      case 'move_pending': if (d.row != null && d.col != null) dispatch({ type: 'MOVE_PENDING', row: d.row, col: d.col }); break;
      case 'ambiguous_stone': if (d.row != null && d.col != null) dispatch({ type: 'AMBIGUOUS_STONE', row: d.row, col: d.col }); break;
    }
  }, [dispatch]);
  useEffect(() => {
    if (!enabled || !visionConnected || typeof subscribeVisionEvents !== 'function') return;
    return subscribeVisionEvents(handleVisionEvent);
  }, [enabled, visionConnected, subscribeVisionEvents, handleVisionEvent]);
  useEffect(() => {
    if (!enabled) return;
    for (const event of syncEvents) {
      handleVisionEvent(event);
    }
  }, [enabled, syncEvents, handleVisionEvent]);
  useEffect(() => {
    if (!enabled) return;
    const id = window.setInterval(() => {
      if (blinkRef.current.length && blinkLedGenRef.current === ledGenRef.current) {
        blinkOn.current = !blinkOn.current;
        void renderLeds(ledGenRef.current);
      }
    }, BLINK_MS);
    return () => window.clearInterval(id);
  }, [enabled, renderLeds]);
  const hintKey = JSON.stringify([hintLeds, hintBlink ?? true]);
  useEffect(() => {
    if (activeRef.current && optsRef.current.paused) {
      const blink = optsRef.current.hintBlink !== false;
      enqueue([{ kind: 'leds', steady: blink ? [] : optsRef.current.hintLeds, blink: blink ? optsRef.current.hintLeds : [] }]);
    }
  }, [hintKey, enqueue]);
  useEffect(() => {
    setStuck(false);
    if (ui.phase !== 'setup' && ui.phase !== 'await') return;
    const id = window.setTimeout(() => setStuck(true), STUCK_MS);
    return () => window.clearTimeout(id);
  }, [ui.phase, ui.setupId]);
  const relight = useCallback(() => { lastLedKey.current = ''; dispatch({ type: 'RELIGHT' }); }, [dispatch]);
  const recheck = useCallback(() => { if (activeRef.current) { genRef.current += 1; dispatch({ type: 'RECHECK' }); } }, [dispatch]);
  return { phase: ui.phase, reason: ui.reason, stage: ui.stage, target: ui.target, missing: ui.missing, extra: ui.extra,
    wrong: ui.wrong, stuck, ledOk, relight, recheck };
}
