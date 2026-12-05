/**
 * useResearchSession: Research-specific session hook.
 * Extends useSessionBase with research mode features:
 * - No turn validation (free stone placement)
 * - Session lifecycle (create/destroy research sessions)
 * - Analysis toggle controls
 */
import { useCallback, useMemo, useState } from 'react';
import { useSessionBase } from './useSessionBase';
import { API, apiPost, authHeaders } from '../api';
import type { GameState } from '../api';
import { useAuth } from '../context/AuthContext';
import { usePaidPosition } from '../features/analysis/usePaidPosition';
import type { BillingQuote } from '../features/membership/types';
import { apiFetch } from '../utils/apiBase';

export interface UseResearchSessionReturn {
    // Session state
    sessionId: string | null;
    gameState: GameState | null;
    error: string | null;
    isConnected: boolean;

    // Session lifecycle
    createSession: (sgf?: string, options?: { skipAnalysis?: boolean; initialMove?: number }) => Promise<string | null>;
    destroySession: () => Promise<void>;

    // Board actions (delegated to useSessionBase)
    onMove: (x: number, y: number) => Promise<void>;
    onPass: () => Promise<void>;
    onNavigate: (nodeId: number) => Promise<void>;
    handleNavAction: (action: 'start' | 'back' | 'back-10' | 'forward' | 'forward-10' | 'end') => Promise<void>;

    // Analysis toggles
    toggleHints: () => Promise<void>;
    toggleOwnership: () => Promise<void>;
    toggleMoveNumbers: () => Promise<void>;
    toggleCoordinates: () => Promise<void>;

    pendingAnalysisQuote: BillingQuote | null;
    analysisBusy: boolean;
    confirmAnalysis: () => Promise<void>;
    cancelAnalysis: () => void;

    // Game analysis
    analyzeGame: (visits?: number) => Promise<void>;
    analysisScan: (visits?: number) => Promise<void>;
}

export interface UseResearchSessionOptions {
    /** 必须传。研究会话的 `/ws/{session_id}` 和对局用的是**同一个**要鉴权的端点，
     *  不传 token 的后果不是「少个参数」而是服务端 `close(1008, "Invalid token")`：
     *  棋盘停在 /api/state 那一帧，摆子（onMove 只发 HTTP、状态全靠推送）看起来
     *  像点了没反应，分析结果也永远不刷新 —— 与 2026-08-25 修的自由对弈那条同病。
     *  本机看不出来，因为 127.0.0.1 上有 sb_token cookie 兜底。 */
    token?: string;
}

export function useResearchSession(options: UseResearchSessionOptions = {}): UseResearchSessionReturn {
    const { token } = options;
    const auth = useAuth();
    const [isConnected, setIsConnected] = useState(false);

    const base = useSessionBase({
        token,
        onStateUpdate: () => {
            setIsConnected(true);
        },
    });

    /* 这一串原来是四个手写 fetch，只带 Content-Type。后果不是「少个头」而是
       **会话没有主人**：POST /api/session 是 get_current_user_optional，没带凭证
       就把 session.user_id 建成 None；随后 /api/state 的 guard_session_reader
       要求 current_user.id ∈ {user_id, player_b_id, player_w_id}，于是 403，
       gameState 永远拿不到，页面卡在「正在分析棋局」进不去 L3。
       本机看不出来，是因为 127.0.0.1 上有 sb_token cookie，浏览器会自动带上，
       建会话和读状态用的是同一个身份；换成 go.sailorvoyage.top 就没这块 cookie。
       统一走 apiPost（api.ts 的 authHeaders 会兜底带上 Bearer），建会话和用会话
       就是同一个身份。 */
    const createSession = useCallback(async (sgf?: string, options?: { skipAnalysis?: boolean; initialMove?: number }): Promise<string | null> => {
        try {
            const data = await apiPost('/api/session?mode=research', {});

            // Load SGF if provided
            if (sgf) {
                await apiPost('/api/sgf/load', {
                    session_id: data.session_id,
                    sgf,
                    skip_analysis: true,
                });

                // Navigate to the target move (SGF loads at root by default)
                const targetMove = options?.initialMove ?? 999;
                if (targetMove > 0) {
                    const redoData = await apiPost('/api/redo', { session_id: data.session_id, n_times: targetMove });
                    // Set initial gameState immediately from redo response to avoid
                    // race conditions with WS initial state or analysis callbacks
                    if (redoData.state) {
                        base.setGameState(redoData.state);
                    }
                }
            }

            // Connect WebSocket (will also fetch state, but we already have it)
            base.setSessionId(data.session_id);
            return data.session_id;
        } catch (err) {
            console.error('Failed to create research session:', err);
            return null;
        }
    }, [base]);

    const destroySession = useCallback(async () => {
        if (base.sessionId) {
            try {
                // 同样要带身份：会话归属校验认的是 current_user.id
                await apiFetch(`/api/session/${base.sessionId}`, { method: 'DELETE', headers: authHeaders() });
            } catch { /* ignore */ }
        }
        base.disconnect();
        setIsConnected(false);
    }, [base]);

    const rawState = base.gameState;
    const snapshotKey = JSON.stringify([base.sessionId, rawState?.game_id, rawState?.current_node_id,
        rawState?.current_node_index, rawState?.history.map(({ move, player }) => [move, player]), rawState?.stones,
        rawState?.board_size, rawState?.komi, rawState?.ruleset]);
    const paid = usePaidPosition({ identityKey: auth.identityKey, status: auth.status, token: auth.token,
        snapshotKey, input: { session_id: base.sessionId ?? undefined }, enabled: !!base.sessionId });
    const gameState = useMemo(() => {
        if (!rawState) return null;
        const result = paid.result;
        const [width, height] = rawState.board_size;
        const letters = 'ABCDEFGHJKLMNOPQRSTUVWXYZ';
        const root = result?.rootInfo;
        return { ...rawState,
            history: rawState.history.map((node) => ({ ...node,
                score: result && node.node_id === rawState.current_node_id ? root?.scoreLead ?? null : null,
                winrate: result && node.node_id === rawState.current_node_id ? root?.winrate ?? null : null,
            })),
            stones: rawState.stones.map(([player, coords, , moveNumber]) => [player, coords, null, moveNumber] as GameState['stones'][number]),
            analysis: result ? { visits: root?.visits, winrate: root?.winrate, score: root?.scoreLead,
                ownership: result.ownership.length === width * height ? Array.from({ length: height }, (_, y) => result.ownership.slice(y * width, (y + 1) * width)) : null,
                moves: result.moves.map((move) => ({ ...move, scoreLead: move.score_lead,
                    coords: move.move.toLowerCase() === 'pass' ? null : [letters.indexOf(move.move[0]), Number(move.move.slice(1)) - 1],
                    scoreLoss: root ? Math.max(0, (root.scoreLead - move.score_lead) * (rawState.player_to_move === 'W' ? -1 : 1)) : undefined,
                })),
            } : { moves: [], ownership: null },
            ui_state: { ...rawState.ui_state, show_hints: paid.showHints && !!result, show_ownership: paid.showOwnership && !!result },
        };
    }, [paid.result, paid.showHints, paid.showOwnership, rawState]);
    const toggleHints = useCallback(() => paid.toggle('hints'), [paid.toggle]);
    const toggleOwnership = useCallback(() => paid.toggle('ownership'), [paid.toggle]);

    const toggleMoveNumbers = useCallback(async () => {
        if (!base.sessionId) return;
        await API.toggleUI(base.sessionId, 'show_move_numbers');
    }, [base.sessionId]);

    const toggleCoordinates = useCallback(async () => {
        if (!base.sessionId) return;
        await API.toggleUI(base.sessionId, 'show_coordinates');
    }, [base.sessionId]);

    const analyzeGame = useCallback(async () => { throw new Error('请在复盘报告页创建全盘报告'); }, []);
    const analysisScan = analyzeGame;

    return {
        sessionId: base.sessionId,
        gameState,
        error: paid.error ?? base.error,
        isConnected,
        createSession,
        destroySession,
        onMove: base.onMove,
        onPass: base.onPass,
        onNavigate: base.onNavigate,
        handleNavAction: base.handleNavAction,
        toggleHints,
        toggleOwnership,
        toggleMoveNumbers,
        toggleCoordinates,
        analyzeGame,
        analysisScan,
        pendingAnalysisQuote: paid.pendingQuote, analysisBusy: paid.busy, confirmAnalysis: paid.confirm, cancelAnalysis: paid.cancel,
    };
}
