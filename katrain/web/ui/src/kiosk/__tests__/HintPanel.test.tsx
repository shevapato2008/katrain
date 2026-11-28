import { render, screen, fireEvent } from '@testing-library/react';
import HintPanel from '../components/physical/HintPanel';

const moves = [
  { move: 'Q16', rank: 1, recommendation: 0.21, coords: [15, 15] as [number, number], vision_rc: [3, 15] as [number, number], winrate: 0.61, score_lead: 2.3, visits: 100 },
  { move: 'D4', rank: 2, recommendation: null, coords: [3, 3] as [number, number], vision_rc: [15, 3] as [number, number], winrate: 0.58, score_lead: 1.9, visits: 80 },
  { move: 'C3', rank: 3, recommendation: 0.12, coords: [2, 2] as [number, number], vision_rc: [16, 2] as [number, number], winrate: 0.55, score_lead: 1.0, visits: 60 },
];

it('renders the ranked coordinates and four metrics and closes', () => {
  const onClose = vi.fn();
  render(<HintPanel moves={moves} timeoutS={30} onClose={onClose} />);
  expect(screen.getByText('AI 支招')).toBeTruthy();
  expect(screen.getByTestId('hint-rank-badge-1')).toHaveTextContent('1');
  expect(screen.getByTestId('hint-rank-badge-2')).toHaveTextContent('2');
  expect(screen.getByTestId('hint-rank-badge-3')).toHaveTextContent('3');
  expect(screen.getByText(/Q16/)).toBeTruthy();
  expect(screen.getByText('推荐度')).toBeTruthy();
  const rows = screen.getAllByTestId('game-hint-row');
  expect(rows[0]).toHaveTextContent('1Q1621%+2.361.0%');
  expect(rows[1]).toHaveTextContent('2D4—+1.958.0%');
  fireEvent.click(screen.getByText('关闭'));
  expect(onClose).toHaveBeenCalled();
});

it('auto-closes after timeoutS with a stable onClose', () => {
  vi.useFakeTimers();
  try {
    const onClose = vi.fn();
    render(<HintPanel moves={moves} timeoutS={30} onClose={onClose} />);
    expect(onClose).not.toHaveBeenCalled();
    vi.advanceTimersByTime(30000);
    expect(onClose).toHaveBeenCalledTimes(1);
  } finally {
    vi.useRealTimers();
  }
});
