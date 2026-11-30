import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Dialog, DialogTitle, DialogContent, DialogActions, Button } from '@mui/material';
import Board from '../../../components/Board';
import type { GameState } from '../../../api';
import { useTranslation } from '../../../hooks/useTranslation';
import { formatGtpCoord } from '../../../utils/gtpCoord';
import { colsFor, rowsFor } from '../../shell/goBoard';
import { Icon } from '../../shell/icons';
import { useVoice } from '../../hooks/useVoice';
import { useLightingWarning } from '../../hooks/useLightingWarning';
import LightingWarningDialog from '../vision/LightingWarningDialog';
import { useGoClock, type GoClockReading } from './goClock';
import { UNKNOWN_RANK, presentPlayerRank, type PlayerRanks } from '../../utils/playerRank';
import './LocalConfirmGame.css';

interface Props {
  gameState: GameState;
  playerRanks?: PlayerRanks;
  input: 'screen' | 'physical';
  point: { x: number; y: number } | null;
  busy: boolean;
  failed: boolean;
  analysisToggles: Record<string, boolean>;
  onToggle: (key: string) => void;
  onSelect: (x: number, y: number) => void;
  onConfirm: () => void;
  onPass: () => void;
  onCount: () => void;
  onResign: (color: 'B' | 'W') => void;
  onAbandon: () => Promise<void>;
  onExit: () => void;
  onPaintedNode: (nodeId: number) => void;
  onExpired: () => void;
  blocked?: boolean;
  suppressDialogs?: boolean;
  physicalPreparation?: 'preparing' | 'ready' | 'error';
  onRetryPreparation?: () => void;
}

const clockText = (seconds: number) => {
  const total = Math.ceil(Math.max(0, seconds));
  return `${String(Math.floor(total / 60)).padStart(2, '0')}:${String(total % 60).padStart(2, '0')}`;
};

export default function LocalConfirmGame({ gameState, playerRanks, input, point, busy, failed, analysisToggles,
  onToggle, onSelect, onConfirm, onPass, onCount, onResign, onAbandon, onExit, onPaintedNode, onExpired, blocked = false, suppressDialogs = false, physicalPreparation, onRetryPreparation }: Props) {
  const { t } = useTranslation();
  const { speak, stop } = useVoice();
  const physicalNotReady = input === 'physical' && physicalPreparation !== undefined && physicalPreparation !== 'ready';
  const preparationFailed = physicalNotReady && physicalPreparation === 'error';
  const emptyStart = gameState.current_node_index === 0 && gameState.handicap === 0;
  const preparationCopy = emptyStart
    ? preparationFailed ? t('game:local_prepare_first_retry', '先拿回尚未确认的棋子，再移开双手，重新准备实体盘。')
      : t('game:local_prepare_empty', '请先清空棋盘并移开双手，准备好后再落子。')
    : t('game:local_prepare_existing', '对齐电子棋谱，拿回未确认棋子，再移开双手。');
  useEffect(() => {
    if (physicalNotReady) return;
    if (gameState.current_node_index > gameState.handicap) return;
    const key = `local-confirm-guide:${gameState.game_id}`;
    try { if (sessionStorage.getItem(key)) return; sessionStorage.setItem(key, '1'); } catch { /* advisory */ }
    speak(input === 'physical' ? 'local_confirm_physical' : 'local_confirm_screen');
  }, [gameState.game_id, gameState.current_node_index, gameState.handicap, input, physicalNotReady, speak]);
  const lightingReason = input === 'physical' && (gameState.local_confirmation?.reason === 'frame_overexposed'
    || gameState.local_confirmation?.reason === 'frame_underexposed') ? gameState.local_confirmation.reason : null;
  const lightingWarning = useLightingWarning(lightingReason, `${gameState.game_id}:${gameState.current_node_id}`, { speak, stop });
  const [dialog, setDialog] = useState<'guide' | 'pass' | 'B' | 'W' | 'abandon' | null>(null);
  const [abandonError, setAbandonError] = useState(false);
  const [abandoning, setAbandoning] = useState(false);
  const abandonPending = useRef(false);
  const [headerSlot, setHeaderSlot] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    // The parent shell mounts the slot in the same commit as this page.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setHeaderSlot(document.getElementById('kiosk-topbar-actions'));
  }, []);
  const blackClock = useGoClock(gameState, 'B', busy ? undefined : onExpired);
  const whiteClock = useGoClock(gameState, 'W', busy ? undefined : onExpired);
  const [frozen, setFrozen] = useState<{ B: GoClockReading | null; W: GoClockReading | null } | null>(null);
  const closeDialog = () => { setDialog(null); setAbandonError(false); stop(); };
  const confirmAbandon = async () => {
    if (abandonPending.current) return;
    abandonPending.current = true;
    setAbandoning(true);
    setAbandonError(false);
    try {
      await onAbandon();
      closeDialog();
    } catch {
      setAbandonError(true);
    } finally {
      abandonPending.current = false;
      setAbandoning(false);
    }
  };
  const beginConfirm = () => { setFrozen({ B: blackClock, W: whiteClock }); onConfirm(); };
  const activeColor = gameState.player_to_move === 'W' ? 'W' : 'B';
  const size = gameState.board_size[0];
  const selected = point ? formatGtpCoord(point.x, point.y, size) : null;
  const confirmation = gameState.local_confirmation;
  const capable = confirmation?.enabled === true && !blocked && !physicalNotReady;
  const reason = confirmation?.reason;
  const error = failed || !!reason;
  const minMoves = gameState.count_min_moves ?? 100;
  const countAvailable = gameState.current_node_index >= minMoves || !!gameState.awaiting_count;
  const guidance = physicalNotReady ? preparationCopy : input === 'physical'
    ? t('game:local_physical_steps', '落子、拿除提子后，移开双手，再按确认。')
    : t('game:local_screen_steps', '点击棋盘选点，可再次点击改选，最后按确认。');
  const errorTitle = reason === 'frame_overexposed' ? t('vision:lighting_overexposed_short', '画面过亮')
    : reason === 'frame_underexposed' ? t('vision:lighting_underexposed_short', '画面过暗')
    : reason === 'multiple_stones' ? t('game:local_multiple_stones', '请只保留这一手')
    : reason === 'capture_remaining' ? t('game:local_capture_remaining', '请拿除提子')
      : reason === 'no_stone' ? t('game:local_no_stone', '还没看到新棋子')
        : reason === 'illegal_move' ? t('game:local_illegal_move', '请重新选择落点')
          : reason === 'unavailable' ? t('game:local_prepare_title', '请先准备好实体盘')
          : t('game:local_retry_title', '这一手尚未确认');
  const errorBody = lightingReason ? t('vision:lighting_warning_short', '移开遮挡；仍有提示请换个位置。')
    : reason === 'multiple_stones' ? t('game:local_multiple_steps', '拿回多下的棋子，再确认。')
    : reason === 'capture_remaining' ? t('game:local_capture_steps', '拿除叉号处的棋子，再确认。')
      : reason === 'no_stone' ? t('game:local_no_stone_steps', '落下一颗棋子，再确认。')
        : reason === 'unavailable' && input === 'physical' ? t('game:local_prepare_retry', '整理盘面，检查相机与标定。')
          : input === 'screen' ? t('game:local_screen_retry', '可改选位置，再确认。')
          : t('game:local_physical_retry', '移开双手，盘面稳定后重试。');

  const header = <div className="lc-header">
    <strong>{t('game:local_pvp', '本地对局')}</strong>
    <span>{t('game:local_move_number', '第 {n} 手').replace('{n}', String(gameState.current_node_index))} · {t('game:board_lines', '{n} 路').replace('{n}', String(size))}</span>
    <button type="button" onClick={() => setDialog('guide')}><Icon name="speaker-high" />{t('game:local_guide', '落子说明')}</button>
    <button type="button" onClick={onExit}><Icon name="arrow-left" />{t('game:exit_game', '退出对局')}</button>
  </div>;

  const seat = (color: 'B' | 'W') => {
    const active = color === activeColor;
    const ownError = active && (error || preparationFailed) && !busy;
    const label = color === 'B' ? t('game:black_side', '黑方') : t('game:white_side', '白方');
    const rank = presentPlayerRank(playerRanks?.[color] ?? UNKNOWN_RANK, t);
    const other = color === 'B' ? t('game:white_side', '白方') : t('game:black_side', '黑方');
    const clock = busy && frozen ? frozen[color] : color === 'B' ? blackClock : whiteClock;
    const running = active && !busy && gameState.timer?.paused === false;
    const copy = busy ? t('game:local_both_paused', '双方计时已暂停')
      : !active ? null : physicalNotReady ? preparationCopy : ownError ? errorBody : selected ? t('game:local_change_selection', '可改选位置') : null;
    return <section key={color} aria-label={t('game:local_seat_panel', '{side}玩家面板').replace('{side}', label)} className={`lc-seat ${active ? 'is-active' : 'is-waiting'}${busy && active ? ' is-busy' : ''}${ownError ? ' is-error' : ''}`}>
      <div className="lc-seat-head"><span className="lc-stone-disc" aria-hidden="true"><img src={`/assets/img/${color}_stone.png`} alt="" /></span>
        <div><div className="lc-side">{label}<span className="lc-pill">{busy ? active ? t('game:local_confirming', '确认中') : t('game:local_wait_short', '请稍候') : active && physicalNotReady ? preparationFailed ? t('game:local_needs_attention', '待处理') : t('game:local_preparing_short', '准备中') : ownError ? t('game:local_needs_attention', '待处理') : active ? t('game:local_playing', '走棋中') : t('game:local_waiting', '等待中')}</span></div>
          <div className="lc-name"><span title={gameState.players_info[color].name || label}>{gameState.players_info[color].name || label}</span><span className="kiosk-player-rank" title={rank.title}>{rank.label}</span></div></div>
      </div>
      <div className={`lc-clock-block${clock?.byoLeft != null ? ' is-byoyomi' : ''}`}>
        <div className="lc-clock-top"><span>{clock?.byoLeft != null ? t('game:local_byoyomi', '读秒时间') : t('game:local_main_left', '剩余主时间')}</span>
          <span className={running ? 'is-running' : ''}>{running ? t('game:local_clock_running', '计时中') : t('game:local_clock_paused', '已暂停')}</span></div>
        <div className="lc-clock">{clock ? clockText(clock.byoLeft ?? clock.mainLeft) : t('game:untimed', '不限时')}</div>
        <div className="lc-clock-sub">{clock?.byoLeft != null ? `${t('game:local_periods_left', '剩 {n} 次').replace('{n}', String(clock.periodsLeft))} · ${gameState.timer?.settings.byo_length} ${t('game:seconds', '秒')}`
          : clock ? `${t('game:local_byoyomi', '读秒')} ${gameState.timer?.settings.byo_length} ${t('game:seconds', '秒')} × ${gameState.timer?.settings.byo_periods} ${t('game:times', '次')}` : null}</div>
      </div>
      <div className="lc-instruction" aria-live={active ? 'polite' : undefined}>
        <h2>{busy ? active ? input === 'physical' ? t('game:local_recognizing', '正在识别') : t('game:local_submitting', '正在确认') : t('game:local_wait_short', '请稍候')
          : !active ? t('game:local_wait_side', '等待{side}').replace('{side}', other) : physicalNotReady ? preparationFailed ? t('game:local_prepare_failed', '实体盘准备失败') : t('game:local_preparing', '正在准备实体盘') : ownError ? errorTitle : selected ? `${t('game:local_selected', '已选')} ${selected}` : t('game:local_your_turn', '轮到你落子')}</h2>
        {copy && <p>{copy}</p>}
      </div>
      <div className="lc-controls">
      <div className="lc-view-toggles" aria-label={t('game:local_board_display', '棋盘显示')}>
        {['coords', 'numbers'].map(key => <button key={key} type="button" aria-pressed={!!analysisToggles[key]} onClick={() => onToggle(key)}>
          <Icon name={key === 'coords' ? 'grid-nine' : 'list-numbers'} />
          <span>{key === 'coords' ? t('Coordinates', '坐标') : t('Move Numbers', '手数')}</span>
          <span className="lc-toggle-state">{analysisToggles[key] ? t('On', '开') : t('Off', '关')}</span>
        </button>)}
      </div>
      <div className="lc-actions">
        <button type="button" disabled={!active || busy || !capable} onClick={() => setDialog('pass')}><Icon name="hand-pointing" />{t('game:pass', '停一手')}</button>
        <button type="button" title={!countAvailable ? t('game:local_count_threshold', '数子需满 {n} 手').replace('{n}', String(minMoves)) : undefined} disabled={!active || busy || blocked || !countAvailable} onClick={onCount}><Icon name="squares-four" />{t('game:count_stones', '数子')}</button>
        <button type="button" className="lc-resign" disabled={busy || blocked} onClick={() => setDialog(color)}><Icon name="flag" />{t('Resign', '认输')}</button>
        <button type="button" className="lc-abandon" disabled={busy} onClick={() => setDialog('abandon')}>
          <svg className="lc-abandon-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="3.5" y="3.5" width="17" height="17" rx="2" /><path d="M8 3.5v17M16 3.5v17M3.5 8h17M3.5 16h17" /><path className="lc-abandon-icon__cross" d="m9.5 9.5 5 5m0-5-5 5" /></svg>
          {t('game:abandon_local', '弃局')}
        </button>
      </div>
      </div>
      <button type="button" className={`lc-confirm${physicalNotReady ? " is-preparation" : ""}`} disabled={preparationFailed ? !active || busy || !onRetryPreparation : !active || busy || !capable || (input === 'screen' && !point)} onClick={preparationFailed ? onRetryPreparation : beginConfirm}>
        <span className="lc-confirm-label">{busy && active ? <span className="lc-spinner" aria-hidden="true" /> : active && !physicalNotReady ? <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m5 12 4 4L19 6" /></svg> : null}
          {busy ? active ? input === 'physical' ? t('game:local_recognizing', '正在识别') : t('game:local_submitting', '正在确认') : t('game:local_wait_short', '请稍候') : active && physicalNotReady ? preparationFailed ? t('game:local_prepare_again', '重新准备实体盘') : t('game:local_preparing_short', '准备中') : active ? ownError ? t('game:local_confirm_again', '重新确认') : t('game:local_confirm_move', '确认落子') : t('game:local_wait_side', '等待{side}').replace('{side}', other)}</span>
        <small>{busy ? t('game:local_both_paused', '双方计时已暂停') : active && physicalNotReady ? t('game:local_prepare_before_move', '准备好后再落子') : active ? selected ? `${selected} · ${t('game:local_confirm_switch', '确认后换方')}` : input === 'screen' ? t('game:local_select_first', '先在棋盘选点') : t('game:local_confirm_switch', '确认后换方') : t('game:local_wait_confirm', '对方确认后再落子')}</small>
      </button>
    </section>;
  };

  return <>
    <LightingWarningDialog t={t} {...lightingWarning} reason={suppressDialogs ? null : lightingWarning.reason} />
    {headerSlot ? createPortal(header, headerSlot) : null}
    <div className="lc-arena" data-testid="local-confirm-game">
      {seat('B')}
      <div className="kiosk-board lc-board" data-testid="game-board">
        {['top', 'left'].map((side) => <div key={side} className={`kiosk-board__ruler kiosk-board__ruler--${side}`}>
          {(side === 'top' ? colsFor(size) : rowsFor(size)).map((text, i) => <span key={i}>{analysisToggles.coords ? text : ''}</span>)}</div>)}
        <div className="kiosk-board__play">
          <Board gameState={gameState} onMove={onSelect} analysisToggles={analysisToggles} externalRulers
            interactionDisabled={input === 'physical' || busy || !capable}
            previewMove={point ? { ...point, color: activeColor } : null} onPaintedNode={onPaintedNode} />
          {(confirmation?.points ?? []).map(({ row, col }) => <span key={`${row}-${col}`} className={`lc-board-marker${reason === 'capture_remaining' ? ' is-capture' : ''}`}
            aria-label={formatGtpCoord(col, size - 1 - row, size)} style={{ left: `${(col + 0.5) / size * 100}%`, top: `${(row + 0.5) / size * 100}%` }}>{reason === 'capture_remaining' ? '×' : ''}</span>)}
        </div>
        {['right', 'bottom'].map((side) => <div key={side} className={`kiosk-board__ruler kiosk-board__ruler--${side}`}>
          {(side === 'bottom' ? colsFor(size) : rowsFor(size)).map((text, i) => <span key={i}>{analysisToggles.coords ? text : ''}</span>)}</div>)}
      </div>
      {seat('W')}
    </div>
    <Dialog open={dialog !== null && !suppressDialogs} onClose={dialog === 'abandon' && abandoning ? undefined : closeDialog} className="kiosk-local-dialog">
      <DialogTitle>{dialog === 'guide' ? t('game:local_guide', '落子说明') : dialog === 'pass' ? t('game:local_pass_confirm', '确认停一手？') : dialog === 'abandon' ? t('game:local_abandon_confirm', '确认弃局？') : t('game:local_side_resigns', '{side}认输？').replace('{side}', dialog === 'B' ? t('game:black_side', '黑方') : t('game:white_side', '白方'))}</DialogTitle>
      <DialogContent>
        <p>{dialog === 'guide' ? guidance : dialog === 'pass' ? point ? t('game:local_pass_discard', '停一手会放弃当前预选位置。') : input === 'physical' ? t('game:local_pass_physical', '请确认实体盘没有尚未确认的落子。') : t('game:local_pass_body', '停一手后将轮到对方。') : dialog === 'abandon' ? t('game:local_abandon_body', '弃局后不保留任何对局记录，也不会出现在复盘页面。') : t('game:resign_local_body', '对方记中盘胜，这局会存进历史对局。')}</p>
        {dialog === 'abandon' && abandonError && <p role="alert">{t('game:local_abandon_failed', '弃局未完成，请重试；当前对局仍然保留。')}</p>}
        {dialog === 'guide' && <>
          <p>{t('game:local_guide_clock', '确认时双方计时暂停，成功后对方计时；失败仍由本方计时。听到确认音、对方区域亮起后，再下下一手。')}</p>
        </>}
      </DialogContent>
      <DialogActions>
        <Button onClick={closeDialog} disabled={dialog === 'abandon' && abandoning}>{dialog === 'guide' ? t('game:local_got_it', '知道了') : t('Cancel', '取消')}</Button>
        {dialog === 'guide' ? <Button disabled={physicalNotReady} onClick={() => speak(input === 'physical' ? 'local_confirm_physical' : 'local_confirm_screen')}>{t('game:local_play_guide', '播放说明')}</Button>
          : dialog === 'abandon' ? <Button variant="contained" color="error" disabled={busy || abandoning} onClick={() => { void confirmAbandon(); }}>{abandoning ? t('game:local_abandoning', '正在弃局…') : t('game:local_abandon_accept', '确认弃局')}</Button>
          : <Button variant="contained" color={dialog === 'pass' ? 'primary' : 'error'} disabled={busy || blocked} onClick={() => {
            const action = dialog; closeDialog();
            if (action === 'pass') { setFrozen({ B: blackClock, W: whiteClock }); onPass(); }
            else if (action === 'B' || action === 'W') onResign(action);
          }}>{dialog === 'pass' ? t('game:local_pass_accept', '确认停一手') : dialog === 'B' ? t('game:local_black_resign_accept', '确认黑方认输') : t('game:local_white_resign_accept', '确认白方认输')}</Button>}
      </DialogActions>
    </Dialog>
  </>;
}
