import { useEffect } from 'react';
import { useTranslation } from '../../../hooks/useTranslation';
import { KIOSK_HINT_PALETTE, type KioskHintCandidate } from '../../../features/analysis/kioskCandidates';
import './hintPanel.css';

interface Props {
  moves: readonly KioskHintCandidate[];
  timeoutS?: number;
  onClose: () => void;
}

export function HintRankBadge({ rank }: { rank: number }) {
  const palette = KIOSK_HINT_PALETTE[rank - 1];
  if (!palette) return null;
  return <span className="hint-rank-badge" style={{ backgroundColor: palette.fill, color: palette.text }}
    data-testid={`hint-rank-badge-${rank}`}>{rank}</span>;
}

export function HintCandidateCount({ count }: { count: number }) {
  const { t } = useTranslation();
  return <span className="hint-candidate-count">{t('game:hint_candidate_count', '{n} 个候选').replace('{n}', String(count))}</span>;
}

export function hintPercent(value: number | null | undefined, precision: number): string {
  return value == null || !Number.isFinite(value) ? '—' : `${(value * 100).toFixed(precision)}%`;
}

export function hintScore(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '—' : `${value >= 0 ? '+' : '−'}${Math.abs(value).toFixed(1)}`;
}

export function HintColumnLabels() {
  const { t } = useTranslation();
  return <><span>{t('live:suggested_move', '着点')}</span><span>{t('live:recommendation', '推荐度')}</span>
    <span>{t('report:score_difference', '目差')}</span><span>{t('live:winrate', '胜率')}</span></>;
}

export default function HintPanel({ moves, timeoutS, onClose }: Props) {
  const { t } = useTranslation();
  useEffect(() => {
    if (timeoutS == null) return;
    const timer = setTimeout(onClose, timeoutS * 1000);
    return () => clearTimeout(timer);
  }, [timeoutS, onClose]);

  const title = t('game:hint_title', 'AI 支招');
  return <section className="game-hint-panel" aria-label={title} data-testid="game-hint-panel">
    <header className="game-hint-panel__head">
      <strong>{title}</strong><HintCandidateCount count={moves.length} />
      <button type="button" className="game-hint-panel__close" onClick={onClose}>{t('Close', '关闭')}</button>
    </header>
    {moves.length ? <>
      <div className="hint-candidate-columns"><HintColumnLabels /></div>
      <div className="game-hint-panel__list" tabIndex={0} aria-label={t('live:recommendation', '推荐度')}>
        {moves.map(move => <div key={move.move} className="game-hint-panel__row" data-testid="game-hint-row">
          <span className="hint-candidate-point"><HintRankBadge rank={move.rank} />{move.move}</span>
          <span>{hintPercent(move.recommendation, 0)}</span><span>{hintScore(move.score_lead)}</span>
          <span>{hintPercent(move.winrate, 1)}</span>
        </div>)}
      </div>
    </> : <p className="game-hint-panel__empty">{t('game:no_hint_candidates', '当前局面暂无候选着点')}</p>}
  </section>;
}
