import { useState } from 'react';
import * as stoneAppearance from '../../components/board/stoneAppearance';
import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { GoBoardSvg, areGoBoardPropsEqual, type GoBoardSvgProps } from './GoBoardSvg';

const { stoneSpriteUrl } = stoneAppearance;
afterEach(() => vi.restoreAllMocks());

describe('GoBoardSvg · 摆谱的两种圈', () => {
  it('remove 画蓝圈、hint 画白圈,各一颗一个', () => {
    const { container } = render(<GoBoardSvg black={['C6']} remove={['C6']} hint={['C7', 'R3']} />);
    expect(container.querySelectorAll('circle.remove')).toHaveLength(1);
    expect(container.querySelectorAll('circle.hint')).toHaveLength(2);
  });
  it('不传就一个都不画(既有消费者不受影响)', () => {
    const { container } = render(<GoBoardSvg black={['C6']} />);
    expect(container.querySelectorAll('circle.remove, circle.hint')).toHaveLength(0);
  });
});

describe('GoBoardSvg last stone', () => {
  it.each([['b', ['D4'], [], '#ffffff'], ['w', [], ['D4'], '#000000']] as const)('marks a %s stone with a contrast hollow ring', (_color, black, white, stroke) => {
    const { container } = render(<GoBoardSvg black={black} white={white} last="D4" />);
    const ring = container.querySelector('circle.mark');
    expect(ring).toHaveStyle({ stroke, fill: 'none' });
  });
  it('does not mark an empty point or pass', () => {
    const { container, rerender } = render(<GoBoardSvg black={['D4']} last="Q16" />);
    expect(container.querySelector('circle.mark')).toBeNull();
    rerender(<GoBoardSvg black={['D4']} last="pass" />);
    expect(container.querySelector('circle.mark')).toBeNull();
  });
});

it('renders shared sprites for real and pending stones without changing their diameter', () => {
  const { container } = render(<GoBoardSvg white={['D4']} pending={{ at: 'Q16', color: 'B' }} />);
  const white = container.querySelector('[data-stone="w"][data-at="D4"] image');
  expect(white).toHaveAttribute('href', stoneSpriteUrl('W', 19, 3, 15));
  expect(white).toHaveAttribute('width', '94');
  expect(white).not.toHaveAttribute('transform');
  expect(container.querySelector('[data-stone="b"][data-at="Q16"] image')).toHaveAttribute('href', stoneSpriteUrl('B', 19, 15, 3));
  expect(container.querySelector('[data-stone="b"][data-at="Q16"] image')).not.toHaveAttribute('transform');
  expect(container.querySelector('.pending-ring')).toBeInTheDocument();
});

describe('GoBoardSvg memoization', () => {
  it('skips re-render when parent re-renders with new equivalent array/record/object instances across all 17 props', () => {
    const renderSpy = vi.spyOn(stoneAppearance, 'useBoardAppearance');

    function Harness() {
      const [tick, setTick] = useState(0);
      return (
        <div>
          <button type="button" onClick={() => setTick((n) => n + 1)}>bump:{tick}</button>
          <GoBoardSvg
            size={19}
            last="D4"
            ghostFor="B"
            muted={false}
            label="board"
            black={['D4']}
            white={['Q16']}
            ghost={['D16']}
            atari={['D4']}
            remove={['Q16']}
            hint={['Q4']}
            highlights={['D4']}
            pending={{ at: 'K10', color: 'B' }}
            window={{ col: 0, row: 0, cols: 10, rows: 10 }}
            numbers={{ D4: '1' }}
            letters={{ C3: 'A' }}
            shapes={{ E5: 'triangle' }}
          />
        </div>
      );
    }

    render(<Harness />);
    expect(renderSpy).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole('button'));
    expect(screen.getByText('bump:1')).toBeInTheDocument();
    expect(renderSpy).toHaveBeenCalledTimes(1);
  });

  it('re-renders whenever any of the 17 props changes', () => {
    const baseProps: GoBoardSvgProps = {
      size: 19,
      last: 'D4',
      ghostFor: 'B',
      muted: false,
      label: 'board',
      black: ['D4'],
      white: ['Q16'],
      ghost: ['D16'],
      atari: ['D4'],
      remove: ['Q16'],
      hint: ['Q4'],
      highlights: ['D4'],
      pending: { at: 'K10', color: 'B' },
      window: { col: 0, row: 0, cols: 10, rows: 10 },
      numbers: { D4: '1' },
      letters: { C3: 'A' },
      shapes: { E5: 'triangle' },
    };

    const changes: Array<[string, Partial<GoBoardSvgProps>]> = [
      ['size', { size: 13 }],
      ['last', { last: 'Q16' }],
      ['ghostFor', { ghostFor: 'W' }],
      ['muted', { muted: true }],
      ['label', { label: 'updated-board' }],
      ['black', { black: ['D4', 'E4'] }],
      ['white', { white: ['Q16', 'R16'] }],
      ['ghost', { ghost: ['D17'] }],
      ['atari', { atari: ['Q16'] }],
      ['remove', { remove: ['D4'] }],
      ['hint', { hint: ['R4'] }],
      ['highlights', { highlights: ['Q16'] }],
      ['pending', { pending: { at: 'K11', color: 'W' } }],
      ['window', { window: { col: 1, row: 0, cols: 10, rows: 10 } }],
      ['numbers', { numbers: { D4: '2' } }],
      ['letters', { letters: { C3: 'B' } }],
      ['shapes', { shapes: { E5: 'square' } }],
    ];

    const renderSpy = vi.spyOn(stoneAppearance, 'useBoardAppearance');
    const { rerender } = render(<GoBoardSvg {...baseProps} />);
    expect(renderSpy).toHaveBeenCalledTimes(1);

    let expectedCount = 1;
    for (const [name, patch] of changes) {
      expect(areGoBoardPropsEqual(baseProps, { ...baseProps, ...patch }), `${name} inequality`).toBe(false);
      rerender(<GoBoardSvg {...baseProps} {...patch} />);
      expectedCount += 1;
      expect(renderSpy, `prop ${name} should trigger re-render`).toHaveBeenCalledTimes(expectedCount);
    }
  });
});

describe('GoBoardSvg software rasterization path', () => {
  it('omits SVG <pattern> tiling when no inkPads are needed, preserving texture <image>, lines, and stars', () => {
    const { container } = render(<GoBoardSvg black={['Q16']} white={['D4']} />);
    expect(container.querySelector('pattern')).toBeNull();
    expect(container.querySelectorAll('defs image, svg > image')).toHaveLength(1);
    expect(container.querySelectorAll('line.ln')).toHaveLength(38);
    expect(container.querySelectorAll('circle.star')).toHaveLength(9);
  });

  it('keeps SVG <pattern> for inkPad matching when shapes or letters are present', () => {
    const { container } = render(<GoBoardSvg black={['Q16']} letters={{ F5: 'A' }} />);
    expect(container.querySelector('pattern')).not.toBeNull();
    expect(container.querySelectorAll('circle.pad')).toHaveLength(1);
  });
});
