/**
 * Custom hook for managing tsumego problem solving logic
 */

import type { BoardVariant } from '../types/boardVariant';
import { useState, useEffect, useCallback, useRef } from 'react';
import {
  parseSGF,
  findChildMove,
  isCorrectPath,
  isSolutionComplete,
  getAIResponse,
  getValidMoves,
  sgfToCoords
} from '../utils/sgfParser';
import type { SGFNode, ParsedSGF } from '../utils/sgfParser';
import { useTsumegoProgress, readLocalProgress, writeLocalProgress } from '../context/TsumegoProgressContext';
import { apiFetch } from '../utils/apiBase';

export interface ProblemDetail {
  id: string;
  level: string;
  category: string;
  hint: string;
  boardSize: number;
  initialBlack: string[];
  initialWhite: string[];
  sgfContent: string;
  board_variant?: BoardVariant;
}

export interface Stone {
  player: 'B' | 'W';
  coords: [number, number];
}

// ============ Capture Logic Utilities ============

/**
 * Get all stones in a connected group (same color, orthogonally connected)
 */
function getGroup(stones: Stone[], startCoord: [number, number], player: 'B' | 'W'): [number, number][] {
  const group: [number, number][] = [];
  const visited = new Set<string>();
  const queue: [number, number][] = [startCoord];

  const stoneMap = new Map<string, 'B' | 'W'>();
  for (const s of stones) {
    stoneMap.set(`${s.coords[0]},${s.coords[1]}`, s.player);
  }

  while (queue.length > 0) {
    const [x, y] = queue.shift()!;
    const key = `${x},${y}`;

    if (visited.has(key)) continue;
    if (stoneMap.get(key) !== player) continue;

    visited.add(key);
    group.push([x, y]);

    // Check orthogonal neighbors
    const neighbors: [number, number][] = [[x-1, y], [x+1, y], [x, y-1], [x, y+1]];
    for (const neighbor of neighbors) {
      const nKey = `${neighbor[0]},${neighbor[1]}`;
      if (!visited.has(nKey) && stoneMap.get(nKey) === player) {
        queue.push(neighbor);
      }
    }
  }

  return group;
}

/**
 * Count liberties (empty adjacent points) of a group
 */
function countLiberties(stones: Stone[], group: [number, number][], boardSize: number): number {
  const liberties = new Set<string>();

  const stoneMap = new Set<string>();
  for (const s of stones) {
    stoneMap.add(`${s.coords[0]},${s.coords[1]}`);
  }

  for (const [x, y] of group) {
    const neighbors: [number, number][] = [[x-1, y], [x+1, y], [x, y-1], [x, y+1]];
    for (const [nx, ny] of neighbors) {
      // Check bounds
      if (nx < 0 || nx >= boardSize || ny < 0 || ny >= boardSize) continue;

      const key = `${nx},${ny}`;
      if (!stoneMap.has(key)) {
        liberties.add(key);
      }
    }
  }

  return liberties.size;
}

/**
 * Find and remove captured stones after a move
 * Returns the new stones array with captured stones removed
 */
function removeCaptures(stones: Stone[], lastMovePlayer: 'B' | 'W', boardSize: number): Stone[] {
  const opponent = lastMovePlayer === 'B' ? 'W' : 'B';
  const captured = new Set<string>();
  const checked = new Set<string>();

  // Check all opponent stones for captures
  for (const stone of stones) {
    if (stone.player !== opponent) continue;

    const key = `${stone.coords[0]},${stone.coords[1]}`;
    if (checked.has(key)) continue;

    const group = getGroup(stones, stone.coords, opponent);
    for (const [gx, gy] of group) {
      checked.add(`${gx},${gy}`);
    }

    const liberties = countLiberties(stones, group, boardSize);
    if (liberties === 0) {
      // This group is captured
      for (const [gx, gy] of group) {
        captured.add(`${gx},${gy}`);
      }
    }
  }

  if (captured.size === 0) {
    return stones;
  }

  // Remove captured stones
  return stones.filter(s => !captured.has(`${s.coords[0]},${s.coords[1]}`));
}

// ============ End Capture Logic ============

export interface MoveResult {
  type: 'correct' | 'incorrect' | 'solved' | 'continue';
  message?: string;
  sound?: 'stone' | 'capture' | 'correct' | 'incorrect' | 'solved';
  captured?: number;
  /** Set on 'correct' when an AI reply is scheduled (~300ms). Read-only metadata for
   *  physical-board orchestration — judging logic is unchanged. */
  scheduledReply?: { player: 'B' | 'W'; coords: [number, number] };
}

export interface TsumegoProblemState {
  // Problem data
  problem: ProblemDetail | null;
  loading: boolean;
  error: string | null;

  // Board state
  boardSize: number;
  stones: Stone[];
  lastMove: [number, number] | null;

  // Solving state
  currentNode: SGFNode | null;
  nextPlayer: 'B' | 'W';
  moveHistory: Stone[];
  isSolved: boolean;
  isFailed: boolean;

  // Try mode (free exploration)
  isTryMode: boolean;

  // Timing
  startTime: number | null;
  elapsedTime: number;
  attempts: number;

  // Hint
  showHint: boolean;
  hintCoords: [number, number] | null;
}

export interface UseTsumegoProblemReturn extends TsumegoProblemState {
  // Actions
  placeStone: (x: number, y: number) => MoveResult | null;
  undo: () => void;
  reset: () => void;
  restartTimer: () => void; // physical mode: (re)start the answer clock so setup time isn't counted
  toggleHint: () => void;

  // Try mode (free exploration)
  enterTryMode: () => void;
  exitTryMode: () => void;

  // Progress
  saveProgress: () => void;
  /**
   * Flush this problem's progress to the unified source (localStorage + server) once.
   * Safe to call on navigate/unmount; no-ops if there was no attempt or it was already
   * persisted this session.
   */
  flushProgress: () => void;
}


export function useTsumegoProblem(problemId: string, options?: { boardVariant?: 'kiosk19' }): UseTsumegoProblemReturn {
  const boardVariant = options?.boardVariant;
  // Unified progress source (safe default when no Provider — see TsumegoProgressContext).
  const { markProgress, progress } = useTsumegoProgress();
  const progressRef = useRef(progress);
  progressRef.current = progress;
  const touchedRef = useRef(false);

  // Problem data
  const [problem, setProblem] = useState<ProblemDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Parsed SGF
  const parsedSGFRef = useRef<ParsedSGF | null>(null);
  const initialStonesRef = useRef<Stone[]>([]);

  // Board state
  const [boardSize, setBoardSize] = useState(19);
  const [stones, setStones] = useState<Stone[]>([]);
  const [lastMove, setLastMove] = useState<[number, number] | null>(null);

  // Solving state
  const [currentNode, setCurrentNode] = useState<SGFNode | null>(null);
  const [nextPlayer, setNextPlayer] = useState<'B' | 'W'>('B');
  const [moveHistory, setMoveHistory] = useState<Stone[]>([]);
  const [isSolved, setIsSolved] = useState(false);
  const [isFailed, setIsFailed] = useState(false);

  // Timing
  const [startTime, setStartTime] = useState<number | null>(null);
  const [elapsedTime, setElapsedTime] = useState(0);
  const [attempts, setAttempts] = useState(0);
  // History is a cumulative baseline; failures in this visit are an additive delta.
  // Keep our own published totals separate so provider echoes are not new history.
  const attemptBaselineRef = useRef(0);
  const localAttemptsRef = useRef(0);
  const publishedAttemptsRef = useRef<number | null>(null);

  // Hint
  const [showHint, setShowHint] = useState(false);
  const [hintCoords, setHintCoords] = useState<[number, number] | null>(null);

  // Try mode (free exploration without judgment)
  const [isTryMode, setIsTryMode] = useState(false);
  const tryModeSnapshotRef = useRef<{
    stones: Stone[];
    lastMove: [number, number] | null;
    currentNode: SGFNode | null;
    nextPlayer: 'B' | 'W';
    moveHistory: Stone[];
    isFailed: boolean;
  } | null>(null);

  // Full pre-failure snapshot so undo() can restore stones captured by a wrong move.
  const failedRecoveryRef = useRef<{
    stones: Stone[];
    lastMove: [number, number] | null;
    moveHistory: Stone[];
    currentNode: SGFNode | null;
    nextPlayer: 'B' | 'W';
  } | null>(null);

  const pendingRepliesRef = useRef<Set<ReturnType<typeof setTimeout>>>(new Set());
  const cancelPendingReplies = useCallback(() => {
    for (const timer of pendingRepliesRef.current) clearTimeout(timer);
    pendingRepliesRef.current.clear();
  }, []);

  // Timer effect
  useEffect(() => {
    if (!startTime || isSolved || isFailed) return;

    const interval = setInterval(() => {
      setElapsedTime(Math.floor((Date.now() - startTime) / 1000));
    }, 1000);

    return () => clearInterval(interval);
  }, [startTime, isSolved, isFailed]);

  // Physical mode: the answer clock should exclude the board-setup time. The page calls this
  // when the board reaches 'ready' (setup complete) to rebase the timer from that moment.
  const restartTimer = useCallback(() => {
    setStartTime(Date.now());
    setElapsedTime(0);
  }, []);

  // Fetch problem data
  useEffect(() => {
    if (!problemId) return;

    let cancelled = false;
    setLoading(true);
    setError(null);
    setProblem(null);
    touchedRef.current = false;

    apiFetch(`/api/v1/tsumego/problems/${problemId}${boardVariant ? `?board_variant=${boardVariant}` : ''}`)
      .then(res => {
        // 只有 404 才是「题不存在」。盒上连不上云端是 503(N9)—— 一律说成 not found 等于
        // 把「没网」讲成「没这道题」。其它状态码照各页 fetch 的惯例抛 `HTTP <status>`。
        if (!res.ok) throw new Error(res.status === 404 ? 'Problem not found' : `HTTP ${res.status}`);
        return res.json();
      })
      .then((data: ProblemDetail) => {
        if (cancelled) return;
        attemptBaselineRef.current = Math.max(progressRef.current[data.id]?.attempts ?? 0, readLocalProgress()[data.id]?.attempts ?? 0);
        localAttemptsRef.current = 0;
        publishedAttemptsRef.current = null;
        setAttempts(attemptBaselineRef.current);
        setIsTryMode(false);
        tryModeSnapshotRef.current = null;
        setProblem(data);
        initializeProblem(data);
        setLoading(false);
      })
      .catch(err => {
        if (cancelled) return;
        setError(err.message);
        setLoading(false);
      });
    return () => {
      cancelled = true;
      cancelPendingReplies();
      flushProgress();
    };
  }, [problemId, boardVariant]);

  // Account history can finish loading after the problem details.
  useEffect(() => {
    if (!problem) return;
    const historyAttempts = progress[problem.id]?.attempts ?? 0;
    if (historyAttempts === publishedAttemptsRef.current) return;
    attemptBaselineRef.current = Math.max(attemptBaselineRef.current, historyAttempts);
    const rebasedAttempts = attemptBaselineRef.current + localAttemptsRef.current;
    setAttempts(rebasedAttempts);
    // A solve/explicit flush may already have published before history loaded.
    // Publish the corrected absolute total once; ignore its provider echo above.
    if (publishedAttemptsRef.current !== null && rebasedAttempts > publishedAttemptsRef.current) {
      publishedAttemptsRef.current = rebasedAttempts;
      const latest = latestRef.current;
      markProgressRef.current(problem.id, {
        completed: latest.isSolved, attempts: rebasedAttempts, lastDuration: latest.elapsedTime,
      });
    }
  }, [problem, progress]);

  // Initialize problem state
  const initializeProblem = useCallback((data: ProblemDetail) => {
    cancelPendingReplies();
    setIsTryMode(false);
    tryModeSnapshotRef.current = null;
    const size = data.boardSize || 19;
    setBoardSize(size);

    // Parse initial stones from API data
    const initialStones: Stone[] = [];

    for (const coordStr of data.initialBlack) {
      const coords = sgfToCoords(coordStr, size);
      if (coords) {
        initialStones.push({ player: 'B', coords });
      }
    }

    for (const coordStr of data.initialWhite) {
      const coords = sgfToCoords(coordStr, size);
      if (coords) {
        initialStones.push({ player: 'W', coords });
      }
    }

    initialStonesRef.current = initialStones;
    setStones(initialStones);
    setMoveHistory([]);
    setLastMove(null);
    setIsSolved(false);
    setIsFailed(false);
    setShowHint(false);
    setHintCoords(null);
    failedRecoveryRef.current = null;

    parsedSGFRef.current = null;
    setCurrentNode(null);
    setNextPlayer('B');
    // Parse SGF if available
    if (data.sgfContent) {
      try {
        const parsed = parseSGF(data.sgfContent);
        parsedSGFRef.current = parsed;
        setCurrentNode(parsed.root);
        setNextPlayer(parsed.nextPlayer);

        // Update hint coords
        const validMoves = getValidMoves(parsed.root);
        const correctMove = validMoves.find(m => m.isCorrect);
        if (correctMove) {
          setHintCoords(correctMove.coords);
        }
      } catch (e) {
        console.error('Failed to parse SGF:', e);
        parsedSGFRef.current = null;
        setCurrentNode(null);
        // Default to black if SGF parse fails
        setNextPlayer('B');
      }
    }

    // Start timing
    setStartTime(Date.now());
    setElapsedTime(0);
  }, [cancelPendingReplies]);

  // Place a stone and validate against SGF tree
  const placeStone = useCallback((x: number, y: number): MoveResult | null => {
    if (pendingRepliesRef.current.size > 0) return null;
    // In normal mode, don't allow moves after solved/failed
    if (!isTryMode && (isSolved || isFailed)) return null;

    // Check if position is already occupied
    const isOccupied = stones.some(s => s.coords[0] === x && s.coords[1] === y);
    if (isOccupied) return null;

    const newStone: Stone = { player: nextPlayer, coords: [x, y] };

    // In try mode, just place stones freely without judgment
    if (isTryMode) {
      let capturedCount = 0;
      setStones(prev => {
        const newStones = [...prev, newStone];
        const afterCaptures = removeCaptures(newStones, newStone.player, boardSize);
        capturedCount = newStones.length - afterCaptures.length;
        return afterCaptures;
      });
      setLastMove([x, y]);
      setMoveHistory(prev => [...prev, newStone]);
      setNextPlayer(prev => prev === 'B' ? 'W' : 'B');
      return {
        type: 'continue',
        sound: capturedCount > 0 ? 'capture' : 'stone',
        captured: capturedCount
      };
    }

    touchedRef.current = true;

    // If no SGF or no current node, just place the stone (free play mode)
    if (!currentNode) {
      let capturedCount = 0;
      setStones(prev => {
        const newStones = [...prev, newStone];
        const afterCaptures = removeCaptures(newStones, newStone.player, boardSize);
        capturedCount = newStones.length - afterCaptures.length;
        return afterCaptures;
      });
      setLastMove([x, y]);
      setMoveHistory(prev => [...prev, newStone]);
      setNextPlayer(prev => prev === 'B' ? 'W' : 'B');
      return {
        type: 'continue',
        sound: capturedCount > 0 ? 'capture' : 'stone',
        captured: capturedCount
      };
    }

    // Find matching move in SGF tree
    const matchingChild = findChildMove(currentNode, nextPlayer, [x, y]);

    if (!matchingChild) {
      // Move not in tree - wrong move
      failedRecoveryRef.current = {
        stones: [...stones],
        lastMove,
        moveHistory: [...moveHistory],
        currentNode,
        nextPlayer,
      };
      setIsFailed(true);
      localAttemptsRef.current += 1;
      setAttempts(attemptBaselineRef.current + localAttemptsRef.current);
      setStones(prev => {
        const newStones = [...prev, newStone];
        return removeCaptures(newStones, newStone.player, boardSize);
      });
      setLastMove([x, y]);
      return { type: 'incorrect', sound: 'incorrect' };
    }

    // Check if this is a correct or wrong path
    const isOnCorrectPath = isCorrectPath(matchingChild);

    if (!isOnCorrectPath) {
      // Explicitly marked as wrong
      failedRecoveryRef.current = {
        stones: [...stones],
        lastMove,
        moveHistory: [...moveHistory],
        currentNode,
        nextPlayer,
      };
      setIsFailed(true);
      localAttemptsRef.current += 1;
      setAttempts(attemptBaselineRef.current + localAttemptsRef.current);
      setStones(prev => {
        const newStones = [...prev, newStone];
        return removeCaptures(newStones, newStone.player, boardSize);
      });
      setLastMove([x, y]);
      return { type: 'incorrect', message: matchingChild.comment, sound: 'incorrect' };
    }

    // Correct move - update state with capture logic
    let capturedCount = 0;
    setStones(prev => {
      const newStones = [...prev, newStone];
      const afterCaptures = removeCaptures(newStones, newStone.player, boardSize);
      capturedCount = newStones.length - afterCaptures.length;
      return afterCaptures;
    });
    setLastMove([x, y]);
    setMoveHistory(prev => [...prev, newStone]);
    setCurrentNode(matchingChild);

    // Check if solved
    if (isSolutionComplete(matchingChild)) {
      setIsSolved(true);
      return { type: 'solved', sound: 'solved' };
    }

    // Get AI response
    const aiResponse = getAIResponse(matchingChild);
    if (aiResponse) {
      // Play AI's response after a short delay
      const timer = setTimeout(() => {
        pendingRepliesRef.current.delete(timer);
        const aiStone: Stone = { player: aiResponse.player, coords: aiResponse.coords };
        setStones(prev => {
          const newStones = [...prev, aiStone];
          return removeCaptures(newStones, aiStone.player, boardSize);
        });
        setLastMove(aiResponse.coords);
        setMoveHistory(prev => [...prev, aiStone]);

        // Move to AI's node
        const aiNode = findChildMove(matchingChild, aiResponse.player, aiResponse.coords);
        if (aiNode) {
          setCurrentNode(aiNode);

          // Check if solved after AI move
          if (isSolutionComplete(aiNode)) {
            setIsSolved(true);
          } else {
            // Update hint for next move
            const validMoves = getValidMoves(aiNode);
            const correctMove = validMoves.find(m => m.isCorrect);
            if (correctMove) {
              setHintCoords(correctMove.coords);
            }
          }
        }

        // Switch player back to user's color after AI responds
        // In tsumego, user always plays the same color (e.g., Black for 黑先)
        setNextPlayer(aiResponse.player === 'B' ? 'W' : 'B');
      }, 300);
      pendingRepliesRef.current.add(timer);
    } else {
      // Only switch player if no AI response (terminal node or free play)
      setNextPlayer(prev => prev === 'B' ? 'W' : 'B');
    }

    return {
      type: 'correct',
      sound: capturedCount > 0 ? 'capture' : 'stone',
      captured: capturedCount,
      ...(aiResponse ? { scheduledReply: aiResponse } : {}),
    };
    // NOTE: moveHistory is intentionally omitted from deps — every code path that mutates
    // moveHistory also calls setStones in the same batch (and `stones` IS a dep), so the
    // memoized closure stays fresh. If a future change decouples a setStones/setMoveHistory
    // pair, revisit this and add moveHistory here.
  }, [stones, nextPlayer, currentNode, isSolved, isFailed, boardSize, isTryMode, lastMove]);

  // Undo last move
  const undo = useCallback(() => {
    if (isSolved) return;
    cancelPendingReplies();
    // A wrong FIRST move leaves moveHistory empty (incorrect moves are never pushed) but
    // isFailed=true. Guard on history alone would strand isFailed forever — the isFailed
    // recovery branch below must still run (kiosk physical 'removing' recovery depends on it).
    // isFailed and isTryMode are mutually exclusive (enterTryMode clears isFailed), so the
    // try-mode branch never coincides with this.
    if (moveHistory.length === 0 && !isFailed) return;

    // Try mode undo - simply remove the last move
    if (isTryMode) {
      const snapshot = tryModeSnapshotRef.current;
      const snapshotMoveCount = snapshot?.moveHistory.length || 0;

      // Don't undo beyond the snapshot state
      if (moveHistory.length <= snapshotMoveCount) return;

      // Remove the last move
      const newHistory = moveHistory.slice(0, -1);

      // Recalculate stones from snapshot + remaining moves
      let newStones = snapshot ? [...snapshot.stones] : [];
      for (const move of newHistory.slice(snapshotMoveCount)) {
        newStones = [...newStones, move];
        newStones = removeCaptures(newStones, move.player, boardSize);
      }

      setStones(newStones);
      setMoveHistory(newHistory);
      setLastMove(newHistory.length > 0 ? newHistory[newHistory.length - 1].coords : (snapshot?.lastMove || null));
      setNextPlayer(prev => prev === 'B' ? 'W' : 'B');

      return;
    }

    // If failed, restore the full pre-failure snapshot (a wrong move may have
    // captured stones — slice(0,-1) cannot bring those back).
    if (isFailed) {
      const snap = failedRecoveryRef.current;
      if (snap) {
        setStones(snap.stones);
        setMoveHistory(snap.moveHistory);
        setLastMove(snap.lastMove);
        setCurrentNode(snap.currentNode);
        setNextPlayer(snap.nextPlayer);
        failedRecoveryRef.current = null;
      } else {
        // Fallback (no snapshot recorded): slices `stones` only — does NOT restore
        // moveHistory/lastMove/currentNode/nextPlayer. The normal failed path always
        // records a snapshot (both incorrect branches in placeStone), so callers must
        // ensure one exists; this branch is a defensive last resort.
        setStones(stones.slice(0, -1));
      }
      setIsFailed(false);
      return;
    }

    // Normal undo - go back to parent node
    if (currentNode && currentNode.parent) {
      // Remove user's move and AI's response if any
      let movesToRemove = 1;
      if (currentNode.parent.parent && currentNode.move?.player !== nextPlayer) {
        // Current node is AI's move, remove both
        movesToRemove = 2;
      }

      const newHistory = moveHistory.slice(0, -movesToRemove);
      let newStones = [...initialStonesRef.current];
      for (const move of newHistory) {
        newStones = removeCaptures([...newStones, move], move.player, boardSize);
      }

      setMoveHistory(newHistory);
      setStones(newStones);
      setLastMove(newHistory.length > 0 ? newHistory[newHistory.length - 1].coords : null);

      // Navigate back in SGF tree
      let newNode = currentNode;
      for (let i = 0; i < movesToRemove && newNode.parent; i++) {
        newNode = newNode.parent;
      }
      setCurrentNode(newNode);

      // Update player
      setNextPlayer(newNode === parsedSGFRef.current?.root
        ? parsedSGFRef.current.nextPlayer
        : (newNode.move?.player === 'B' ? 'W' : 'B'));

      // Update hint
      const validMoves = getValidMoves(newNode);
      const correctMove = validMoves.find(m => m.isCorrect);
      setHintCoords(correctMove?.coords ?? null);
    }
  }, [cancelPendingReplies, moveHistory, stones, currentNode, nextPlayer, isSolved, isFailed, isTryMode, boardSize]);

  // Reset problem
  const reset = useCallback(() => {
    if (problem) {
      initializeProblem(problem);
      if (!isTryMode) {
        touchedRef.current = true;
        localAttemptsRef.current += 1;
        setAttempts(attemptBaselineRef.current + localAttemptsRef.current);
      }
    }
  }, [problem, initializeProblem, isTryMode]);

  // Toggle hint
  const toggleHint = useCallback(() => {
    setShowHint(prev => !prev);
  }, []);

  // Enter try mode - save current state and allow free exploration
  const enterTryMode = useCallback(() => {
    if (isTryMode || isSolved || pendingRepliesRef.current.size > 0) return;

    // Save current state
    tryModeSnapshotRef.current = {
      stones: [...stones],
      lastMove,
      currentNode,
      nextPlayer,
      moveHistory: [...moveHistory],
      isFailed
    };
    // Only drop the failed snapshot when NOT currently failed. Entering try mode WHILE
    // failed is supported (setIsFailed(false) below); exitTryMode restores isFailed from
    // its snapshot, so the failed snapshot must survive the fail→try→exit round trip for
    // a later undo() to still restore fully. Cross-problem staleness is prevented by
    // initializeProblem/reset clearing unconditionally.
    if (!isFailed) failedRecoveryRef.current = null;

    setIsTryMode(true);
    setIsFailed(false); // Clear failed state in try mode
  }, [isTryMode, isSolved, stones, lastMove, currentNode, nextPlayer, moveHistory, isFailed]);

  // Exit try mode - restore saved state
  const exitTryMode = useCallback(() => {
    if (!isTryMode) return;

    const snapshot = tryModeSnapshotRef.current;
    if (snapshot) {
      setStones(snapshot.stones);
      setLastMove(snapshot.lastMove);
      setCurrentNode(snapshot.currentNode);
      setNextPlayer(snapshot.nextPlayer);
      setMoveHistory(snapshot.moveHistory);
      setIsFailed(snapshot.isFailed);
    }

    setIsTryMode(false);
    tryModeSnapshotRef.current = null;
  }, [isTryMode]);

  // ---- Progress persistence (unified source: localStorage live + server terminal-once) ----
  //
  // D2/R3: server (unified) write fires at most ~once per problem — on the isSolved false->true
  // transition, or on leave/unmount flush. A wrong move (isFailed) only refreshes localStorage,
  // never the server (fixes the old "save on every wrong move" bug).

  // Guards (reset per problem):
  //  - serverPersistedRef: the unified/server write already happened this session for this problem.
  //  - prevSolvedRef: previous isSolved value, to detect the false->true edge.
  const serverPersistedRef = useRef(false);
  const prevSolvedRef = useRef(false);
  const currentProblemIdRef = useRef<string | null>(null);

  // Latest values captured for the unmount cleanup (which runs with stale closure otherwise).
  const latestRef = useRef({ problem, isSolved, attempts, elapsedTime, moveHistoryLen: moveHistory.length });
  latestRef.current = { problem, isSolved, attempts, elapsedTime, moveHistoryLen: moveHistory.length };

  // markProgress is stable per token but capture it in a ref for the unmount cleanup.
  const markProgressRef = useRef(markProgress);
  markProgressRef.current = markProgress;

  // Reset per-problem guards whenever the loaded problem changes.
  useEffect(() => {
    if (problem && currentProblemIdRef.current !== problem.id) {
      currentProblemIdRef.current = problem.id;
      serverPersistedRef.current = false;
      prevSolvedRef.current = false;
    }
  }, [problem]);

  // localStorage-only write (no in-memory/server) — used for non-terminal/wrong-move caching.
  const cacheLocalProgress = useCallback((completed: boolean) => {
    if (!problem) return;
    writeLocalProgress(problem.id, {
      completed,
      attempts,
      lastDuration: elapsedTime,
      lastAttemptAt: new Date().toISOString(),
    });
  }, [problem, attempts, elapsedTime]);

  // Unified write through the progress source (localStorage + server when authenticated).
  // Marks serverPersistedRef so flush/unmount won't double-post.
  // Reads from latestRef (not the callback closure) so same-instance prev/next flushes
  // always persist the CURRENT attempts/elapsedTime/isSolved, never a stale closure value.
  const persistProgress = useCallback(() => {
    const { problem: p, isSolved: solved, attempts: att, elapsedTime: et } = latestRef.current;
    if (!p) return;
    serverPersistedRef.current = true;
    publishedAttemptsRef.current = att;
    markProgressRef.current(p.id, { completed: solved, attempts: att, lastDuration: et });
  }, []);

  // Backward-compat entry point. Routes through the unified write (localStorage + server).
  const saveProgress = useCallback(() => {
    persistProgress();
  }, [persistProgress]);

  // Flush on leave: if this problem had any attempt and wasn't already persisted this
  // session, write once. Safe to call repeatedly (guarded by serverPersistedRef).
  const flushProgress = useCallback(() => {
    const { problem: p } = latestRef.current;
    if (!p) return;
    if (serverPersistedRef.current) return;
    if (!touchedRef.current) return;
    persistProgress();
  }, [persistProgress]);

  // Server/unified write fires ONLY on the isSolved false->true transition (once per problem).
  useEffect(() => {
    if (isSolved && !prevSolvedRef.current) {
      prevSolvedRef.current = true;
      if (!serverPersistedRef.current && problem) {
        serverPersistedRef.current = true;
        publishedAttemptsRef.current = attempts;
        markProgress(problem.id, { completed: true, attempts, lastDuration: elapsedTime });
      }
    } else if (!isSolved) {
      prevSolvedRef.current = false;
    }
    // attempts/elapsedTime intentionally read at transition time (not deps) — we want the
    // values current at the moment of solving, and avoid re-firing on their changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isSolved, problem]);

  // Wrong move: refresh localStorage cache only (no server spam).
  useEffect(() => {
    if (isFailed) {
      cacheLocalProgress(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isFailed]);

  // Flush once on unmount (navigate away) if there was an unpersisted attempt.
  useEffect(() => {
    return () => {
      const { problem: p, isSolved: solved, attempts: att, elapsedTime: et } = latestRef.current;
      if (!p) return;
      if (serverPersistedRef.current) return;
      if (!touchedRef.current) return;
      serverPersistedRef.current = true;
      publishedAttemptsRef.current = att;
      markProgressRef.current(p.id, { completed: solved, attempts: att, lastDuration: et });
    };
  }, []);

  return {
    // State
    problem,
    loading,
    error,
    boardSize,
    stones,
    lastMove,
    currentNode,
    nextPlayer,
    moveHistory,
    isSolved,
    isFailed,
    isTryMode,
    startTime,
    elapsedTime,
    attempts,
    showHint,
    hintCoords,

    // Actions
    placeStone,
    undo,
    reset,
    restartTimer,
    toggleHint,
    enterTryMode,
    exitTryMode,
    saveProgress,
    flushProgress
  };
}
