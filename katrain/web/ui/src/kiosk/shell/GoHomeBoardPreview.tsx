import type { CSSProperties, ReactNode } from 'react';

import { getBoardStylePalette, useBoardAppearance } from '../../components/board/stoneAppearance';
import './goHomeBoardPreview.css';

export function GoHomeBoardPreview({ children, className }: { children: ReactNode; className?: string }) {
  const { boardStyle } = useBoardAppearance();
  const palette = getBoardStylePalette(boardStyle);
  const style = {
    '--go-preview-frame-light': palette.previewFrameLight,
    '--go-preview-frame-dark': palette.previewFrameDark,
    '--gb-line': palette.gridColor,
    '--go-preview-star': palette.starColor,
  } as CSSProperties;

  return <div className={className ? `go-home-board ${className}` : 'go-home-board'} style={style}>{children}</div>;
}
