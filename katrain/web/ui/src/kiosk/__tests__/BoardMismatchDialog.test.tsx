import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { render, screen, fireEvent } from '@testing-library/react';
import BoardMismatchDialog from '../components/physical/BoardMismatchDialog';

const base = { open: true, boardSize: 19, onAdoptObserved: vi.fn(), onRestored: vi.fn(), onNotStone: vi.fn() };

it('lists extra and missing stones with GTP labels', () => {
  render(<BoardMismatchDialog {...base} positions={[[15, 15, 1]]} missing={[[3, 3, 2]]} playerToMove="B" />);
  expect(screen.getByText(/黑 Q4/)).toBeTruthy();   // row15,col15 -> Q4
  expect(screen.getByText(/白 D16/)).toBeTruthy();  // row3,col3  -> D16
});

it('adopt button only for a single same-color extra stone', () => {
  const onAdopt = vi.fn();
  render(<BoardMismatchDialog {...base} onAdoptObserved={onAdopt} positions={[[15, 15, 1]]} missing={[]} playerToMove="B" />);
  fireEvent.click(screen.getByRole('button', { name: /采纳为我的落子/ }));
  expect(onAdopt).toHaveBeenCalledWith(15, 3);       // x=col=15, y=18-15=3
});

it('disables duplicate actions and shows a retryable verification failure', () => {
  const { rerender } = render(<BoardMismatchDialog {...base} positions={[[15, 15, 1]]} missing={[]} playerToMove="B" pending />);
  expect(screen.getByRole('button', { name: '正在核对盘面…' })).toBeDisabled();
  expect(screen.getByRole('button', { name: '不是落子' })).toBeDisabled();
  expect(screen.getByRole('button', { name: /采纳为我的落子/ })).toBeDisabled();
  rerender(<BoardMismatchDialog {...base} positions={[]} missing={[[1, 4, 2]]} playerToMove="B" error="核对失败，请重试" />);
  expect(screen.getByRole('alert')).toHaveTextContent('核对失败，请重试');
  expect(screen.getByRole('button', { name: '重试核对' })).toBeEnabled();
  expect(screen.queryByRole('button', { name: /采纳为我的落子/ })).toBeNull();
});

it('places the recovery error before helper content and the missing point', () => {
  render(<BoardMismatchDialog {...base} positions={[]} missing={[[1, 4, 2]]} playerToMove="B" error="盘面核对失败，请重试" />);
  const alert = screen.getByRole('alert');
  const helper = screen.getByText('请看左侧紫圈标出的交叉点，再核对实体棋盘。');
  const missing = screen.getByText(/白 E18/);
  expect(alert.compareDocumentPosition(helper) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(alert.compareDocumentPosition(missing) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(screen.getByRole('button', { name: '重试核对' })).toBeEnabled();
});

it('invokes onExit on Escape key and backdrop click', () => {
  const onExit = vi.fn();
  const { baseElement } = render(
    <BoardMismatchDialog {...base} onExit={onExit} positions={[[15, 15, 1]]} missing={[]} playerToMove="B" />,
  );

  fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape', code: 'Escape' });
  expect(onExit).toHaveBeenCalledTimes(1);

  const backdrop = baseElement.querySelector('.MuiDialog-container')!;
  fireEvent.mouseDown(backdrop);
  fireEvent.click(backdrop);
  expect(onExit).toHaveBeenCalledTimes(2);
  expect(onExit).toHaveBeenLastCalledWith();
});

it('keeps 退出对局 enabled and invokes onExit even when pending is true', () => {
  const onExit = vi.fn();
  render(<BoardMismatchDialog {...base} onExit={onExit} positions={[[15, 15, 1]]} missing={[]} playerToMove="B" pending />);

  const exitBtn = screen.getByRole('button', { name: '退出对局' });
  expect(exitBtn).toBeEnabled();
  fireEvent.click(exitBtn);
  expect(onExit).toHaveBeenCalledTimes(1);
});

it('overrides dialog-typography.css cascade for side-dialog title/exit button and scopes calib-light danger to .is-danger', () => {
  const goScreensCss = readFileSync(resolve(__dirname, '../../kiosk-shell/go-screens.css'), 'utf8');
  const dialogTypographyCss = readFileSync(resolve(__dirname, '../../kiosk-shell/dialog-typography.css'), 'utf8');

  const style1 = document.createElement('style');
  style1.textContent = goScreensCss;
  const style2 = document.createElement('style');
  style2.textContent = dialogTypographyCss;
  document.head.append(style1, style2);
  document.body.setAttribute('data-kiosk-typography', '');

  try {
    render(<BoardMismatchDialog {...base} onExit={vi.fn()} positions={[[15, 15, 1]]} missing={[]} playerToMove="B" />);
    const title = screen.getByRole('heading', { name: '盘面与对局不一致' });
    const exitBtn = screen.getByRole('button', { name: '退出对局' });
    expect(getComputedStyle(title).fontSize).toBe('21px');
    expect(getComputedStyle(title).flexShrink).toBe('1');
    expect(getComputedStyle(exitBtn).fontSize).toBe('16px');
    expect(getComputedStyle(exitBtn).flexShrink).toBe('0');
    expect(getComputedStyle(exitBtn).whiteSpace).toBe('nowrap');

    // Verify go-screens.css side-dialog scrim dims from top: 0 and calib-light secondary stays neutral without .is-danger
    const actions = document.createElement('div');
    actions.className = 'calib-light-actions';
    const backBtn = document.createElement('button');
    backBtn.className = 'kiosk-btn kiosk-btn--secondary';
    const cancelBtn = document.createElement('button');
    cancelBtn.className = 'kiosk-btn kiosk-btn--secondary is-danger';
    actions.append(cancelBtn, backBtn);
    document.body.appendChild(actions);
    try {
      expect(getComputedStyle(backBtn).marginRight).not.toBe('auto');
      expect(getComputedStyle(cancelBtn).marginRight).toBe('auto');
    } finally {
      actions.remove();
    }
    expect(goScreensCss).toMatch(/\.kiosk-game-side-dialog \.MuiDialog-container::before\s*\{[^}]*top:\s*0\b/);
  } finally {
    document.body.removeAttribute('data-kiosk-typography');
    style1.remove();
    style2.remove();
  }
});
