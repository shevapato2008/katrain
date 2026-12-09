import { memo, useEffect, useId, useMemo, useState } from 'react';
import {
  type BoardStylePalette,
  getBoardStylePalette,
  getBoardTextureUrl,
  getCachedScaledBoardTextureUrl,
  preloadScaledBoardTextureUrl,
  stoneSpriteUrl,
  type BoardStyleId,
  type StoneStyleId,
  useBoardAppearance,
} from '../../components/board/stoneAppearance';
import { boardExtent, coordToXY, lineAt, starsFor, windowViewBox, type GoWindow } from './goBoard';

const U = 100;                 // SVG 内部单位
const LINE_W = U * 0.030;      // 19 路比 15 路密,线宽按格距收一档,否则盘面糊成一片
const EDGE_W = U * 0.048;      // 最外一圈粗一档,和真木盘一样
const STAR_R = U * 0.075;
const STONE_R = U * 0.47;

/**
 * 一块围棋盘的 SVG —— 镜像栏、对局屏、做题屏共用。
 * 算式全部来自 `goBoard.ts`;长相(线色、子色、标记)在 `go-screens.css` 的 `.gob` 一组。
 * 逐字对着稿子 `sample-go/go-kiosk.tmpl.html` 的 `gosvg()` 搬。
 *
 * ## 两条来自规范 §13 的硬要求
 *
 * ① **paint server 的 id 必须每个实例都不一样。** `url(#gr)` 永远解析到文档里**第一个**
 *    同名的;一页上有好几块盘时,一旦第一个落进 `display:none` 的那一台,**所有盘的浅色底
 *    一起失效** —— 象棋整块盘变黑褐就是这么来的。稿子用自增计数器,这里用 React `useId()`,
 *    它对 SSR 和并发渲染也成立。
 * ② **木纹那层 `mix-blend-mode: multiply` 必须有显式 `isolation: isolate` 祖先**,
 *    否则它不只跟盘面浅底相乘,而是一路穿透跟底下那圈深色木框一起相乘。
 *    `.gob { isolation: isolate }` 写在 `go-screens.css` 里 —— **即使现在没抄木纹也留着**,
 *    因为它同时是「这块盘自成一个混合上下文」这件事本身。
 *
 * ③ **落子区那层木纹取的是共享的 `BOARD_ASSETS.board`,不是这里自己写的一个路径。**
 *    2026-08-26 量到:同一块物理棋盘在盒内是**两个颜色** —— 走 canvas 那条的屏
 *    (`LiveBoard`,屏 05/20/21)画 `board.png`,均值 (199,152,73);走这块 SVG 的屏
 *    (02/04/17/25)只有 token 渐变,均值 (211,180,126)。用户在同一台机器上换个屏,
 *    盘就换一块木头。⇒ 并到 canvas 那条:`LiveBoard` 取的就是 `BOARD_ASSETS`
 *    (`live/LiveBoard.tsx:346`),这里取同一个常量,**两条路要再分岔得先改到同一行**,
 *    所以不另立一条闸去比对两个字面量。
 *    渐变没删,退到贴图**底下当回落**:图取不到时盘仍是木色而不是一片白 ——
 *    `stubBackendStatics` 之外的场合(后端没起)照样是一块看得出是棋盘的盘。
 *    贴图铺法与 canvas 一致(`boardUtils.ts:105` 的 `drawImage` 拉满落子区),
 *    所以 `preserveAspectRatio="none"`——`meet` 会留边,那就又是两个长相。
 *
 * 稿子那层是 `--oak` ×0.36 multiply(均值 184,148,97),和本仓这张 `board.png` 不是同一张;
 * 要不要把 oak 收进上游共享包是**四个产品一起的决定**,与本文件内部统一这件事不冲突。
 */
export interface GoBoardSvgProps {
  size?: number;
  /** 坐标写成 `"Q16"`,不是 `[x, y]` —— 记谱、接口、日志全是这套写法,少一层换算就少一处错。 */
  black?: readonly string[];
  white?: readonly string[];
  last?: string;
  /** 候选点(「下一手该落这儿」的灯位 / 题目提示):半透明圈,**不画成棋子**。 */
  ghost?: readonly string[];
  /** 需要按棋色区分的空点提示；摆谱下一手改用 pending 棋子。 */
  ghostFor?: 'B' | 'W';
  /** 摆谱下一手：先画真实颜色的棋子，再用对比色圈标出待摆点。 */
  pending?: { at: string; color: 'B' | 'W' };
  /** 被叫吃的子:红方框,**不换子的颜色** —— 换颜色会和「这颗子是什么色」打架。 */
  atari?: readonly string[];
  /** 摆谱:该拿走的点(蓝灯)。圈的颜色就是那颗灯的颜色(`LED_HEX.remove`),画在子**之后**,压在子上也看得见。 */
  remove?: readonly string[];
  /** 摆谱:AI 支招候选点(白灯)。 */
  hint?: readonly string[];
  /** 还没有真盘面可镜像时压暗。空盘和「看不到盘」是两回事,压暗说的是后者。 */
  muted?: boolean;
  label?: string;
  /* ── 以下五个 2026-08-24(屏 25 课程 · 小节讲解)加,**四个既有消费者一个都不传** ──
     教程图不是一局棋:它带手数号、字母、记号,而且书上印的大多只是棋盘一角。
     这几样落在这块盘上而不是另开一块,理由在 `goBoard.ts` 的文件头:
     跳 I、行号 1 在最下、九星按路数换、留白 0.5 格 —— 每一条都容易抄错,抄错了还挺像。
     (`components/tutorials/SGFBoard.tsx` 画得出这些,但它的边距是 0.75 格 ——
      配 kiosk 那条 0.5 格的刻度带,两端各差 5.59px,而几何闸的容差是 1.5。) */
  /** 手数号,`{ "Q16": "1" }`。**画在子上** —— 调用方负责只传这一步该显示的那些。 */
  numbers?: Readonly<Record<string, string>>;
  /** 空交叉点上的字母(书正文里的「A 方面」)。 */
  letters?: Readonly<Record<string, string>>;
  /** 空交叉点上的记号:`triangle` / `square` / `circle` / `cross`。 */
  shapes?: Readonly<Record<string, string>>;
  /** 「说的就是这几颗」——子上加一个三角,**不换子的颜色**(同 `atari` 那条理由)。 */
  highlights?: readonly string[];
  /** 只看一角。不传 = 全盘。线照全盘画,由 viewBox 裁 —— 见 `windowViewBox`。 */
  window?: GoWindow;
}

const EMPTY_STRINGS: readonly string[] = [];

function stringArraysEqual(a?: readonly string[], b?: readonly string[]): boolean {
  if (a === b) return true;
  const aa = a ?? EMPTY_STRINGS;
  const bb = b ?? EMPTY_STRINGS;
  if (aa.length !== bb.length) return false;
  for (let i = 0; i < aa.length; i += 1) {
    if (aa[i] !== bb[i]) return false;
  }
  return true;
}

function stringRecordsEqual(
  a?: Readonly<Record<string, string>>,
  b?: Readonly<Record<string, string>>,
): boolean {
  if (a === b) return true;
  if (!a || !b) {
    const present = a ?? b;
    return !present || Object.keys(present).length === 0;
  }
  const keysA = Object.keys(a);
  const keysB = Object.keys(b);
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (!Object.prototype.hasOwnProperty.call(b, key) || a[key] !== b[key]) return false;
  }
  return true;
}

function pendingEqual(
  a?: { at: string; color: 'B' | 'W' },
  b?: { at: string; color: 'B' | 'W' },
): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.at === b.at && a.color === b.color;
}

function windowEqual(a?: GoWindow, b?: GoWindow): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  return a.col === b.col && a.row === b.row && a.cols === b.cols && a.rows === b.rows;
}

// eslint-disable-next-line react-refresh/only-export-components
export function areGoBoardPropsEqual(prev: GoBoardSvgProps, next: GoBoardSvgProps): boolean {
  if (prev === next) return true;
  return (
    (prev.size ?? 19) === (next.size ?? 19) &&
    prev.last === next.last &&
    prev.ghostFor === next.ghostFor &&
    (prev.muted ?? false) === (next.muted ?? false) &&
    prev.label === next.label &&
    pendingEqual(prev.pending, next.pending) &&
    windowEqual(prev.window, next.window) &&
    stringArraysEqual(prev.black, next.black) &&
    stringArraysEqual(prev.white, next.white) &&
    stringArraysEqual(prev.ghost, next.ghost) &&
    stringArraysEqual(prev.atari, next.atari) &&
    stringArraysEqual(prev.remove, next.remove) &&
    stringArraysEqual(prev.hint, next.hint) &&
    stringArraysEqual(prev.highlights, next.highlights) &&
    stringRecordsEqual(prev.numbers, next.numbers) &&
    stringRecordsEqual(prev.letters, next.letters) &&
    stringRecordsEqual(prev.shapes, next.shapes)
  );
}

const GoBoardStaticGrid = memo(function GoBoardStaticGrid({
  size,
  gridColor,
  starColor,
}: {
  size: number;
  gridColor: string;
  starColor: string;
}) {
  const lines = [];
  for (let i = 0; i < size; i += 1) {
    const w = i === 0 || i === size - 1 ? EDGE_W : LINE_W;
    lines.push(
      <line key={`h${i}`} className="ln" x1={lineAt(0, U)} y1={lineAt(i, U)} x2={lineAt(size - 1, U)} y2={lineAt(i, U)} stroke={gridColor} strokeWidth={w} />,
      <line key={`v${i}`} className="ln" x1={lineAt(i, U)} y1={lineAt(0, U)} x2={lineAt(i, U)} y2={lineAt(size - 1, U)} stroke={gridColor} strokeWidth={w} />,
    );
  }
  return (
    <>
      {lines}
      {starsFor(size).map(([x, y]) => (
        <circle key={`s${x}-${y}`} className="star" cx={lineAt(x, U)} cy={lineAt(y, U)} r={STAR_R} fill={starColor} />
      ))}
    </>
  );
});

const GoBoardStone = memo(function GoBoardStone({
  c,
  size,
  isBlack,
  stoneStyle,
}: {
  c: string;
  size: number;
  isBlack: boolean;
  stoneStyle: StoneStyleId;
}) {
  const { x: col, y: row } = coordToXY(c, size);
  const x = lineAt(col, U);
  const y = lineAt(row, U);
  return (
    <g data-stone={isBlack ? 'b' : 'w'} data-at={c}>
      {!isBlack && stoneStyle === 'jade-agate' && (
        <circle
          cx={x + STONE_R * 0.12}
          cy={y + STONE_R * 0.12}
          r={STONE_R * 0.86}
          fill="rgba(255, 243, 210, 0.25)"
        />
      )}
      <image href={stoneSpriteUrl(isBlack ? 'B' : 'W', size, col, row, stoneStyle)} x={x - STONE_R} y={y - STONE_R} width={STONE_R * 2} height={STONE_R * 2} />
    </g>
  );
});

const BoardTextureBackground = memo(function BoardTextureBackground({
  W,
  uid,
  palette,
  boardStyle,
  hasInkPads,
}: {
  W: number;
  uid: string;
  palette: BoardStylePalette;
  boardStyle: BoardStyleId;
  hasInkPads: boolean;
}) {
  const rawUrl = getBoardTextureUrl(boardStyle);
  const [textureHref, setTextureHref] = useState(() => getCachedScaledBoardTextureUrl(rawUrl));
  useEffect(() => {
    let active = true;
    const immediate = getCachedScaledBoardTextureUrl(rawUrl);
    setTextureHref(immediate);
    if (immediate === rawUrl) {
      void preloadScaledBoardTextureUrl(rawUrl).then((resolved) => {
        if (active && resolved !== rawUrl) setTextureHref(resolved);
      });
    }
    return () => { active = false; };
  }, [rawUrl]);

  if (hasInkPads) {
    return (
      <>
        <defs>
          <linearGradient id={`gw-${uid}`} x1="0" y1="0" x2="1" y2="1">
            <stop offset="0" stopColor={palette.woodFill} />
            <stop offset="1" stopColor={palette.woodSecondary} />
          </linearGradient>
          <pattern id={`gr-${uid}`} patternUnits="userSpaceOnUse" x="0" y="0" width={W} height={W}>
            <rect width={W} height={W} fill={`url(#gw-${uid})`} />
            <image href={textureHref} x="0" y="0" width={W} height={W} preserveAspectRatio="none" />
          </pattern>
        </defs>
        <rect width={W} height={W} fill={`url(#gr-${uid})`} />
      </>
    );
  }
  return (
    <>
      <defs>
        <linearGradient id={`gw-${uid}`} x1="0" y1="0" x2="1" y2="1">
          <stop offset="0" stopColor={palette.woodFill} />
          <stop offset="1" stopColor={palette.woodSecondary} />
        </linearGradient>
      </defs>
      <rect width={W} height={W} fill={`url(#gw-${uid})`} />
      <image href={textureHref} x="0" y="0" width={W} height={W} preserveAspectRatio="none" />
    </>
  );
});

function GoBoardSvgImpl({
  size = 19, black = [], white = [], last, ghost = [], ghostFor, pending, atari = [], remove = [], hint = [], muted = false, label,
  numbers, letters, shapes, highlights = [], window: win,
}: GoBoardSvgProps) {
  const uid = useId().replace(/:/g, '');
  const { boardStyle, stoneStyle } = useBoardAppearance();
  const palette = getBoardStylePalette(boardStyle);
  const W = boardExtent(size, U);
  const P = (c: string) => {
    const { x, y } = coordToXY(c, size);
    return { x: lineAt(x, U), y: lineAt(y, U) };
  };

  const hasInkPads = Boolean(
    (shapes && Object.keys(shapes).length > 0) || (letters && Object.keys(letters).length > 0),
  );
  const blackSet = useMemo(() => new Set(black), [black]);
  /** 子上的号和三角取**对比色**:黑子上白、白子上深。空点上的字/记号走墨色。 */
  const onBlack = (c: string) => blackSet.has(c);

  /** 空点上的字母和记号:先垫一颗盘色小圆,不然 24px 的格线从字底下穿过去,7″ 屏读不出。 */
  const inkPad = (x: number, y: number, key: string) => (
    <circle key={key} className="pad" cx={x} cy={y} r={STONE_R * 0.62} fill={`url(#gr-${uid})`} />
  );

  return (
    <svg
      className={muted ? 'gob is-muted' : 'gob'}
      viewBox={win ? windowViewBox(win, U) : `0 0 ${W} ${W}`}
      preserveAspectRatio="xMidYMid meet"
      role={label ? 'img' : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
    >
      <BoardTextureBackground W={W} uid={uid} palette={palette} boardStyle={boardStyle} hasInkPads={hasInkPads} />
      <GoBoardStaticGrid size={size} gridColor={palette.gridColor} starColor={palette.starColor} />
      {ghost.map((c) => {
        const p = P(c);
        // `ghost--b` / `ghost--w` 只改颜色,几何一个字不动 —— 见 `ghostFor` 那段。
        const cls = ghostFor ? `ghost ghost--${ghostFor.toLowerCase()}` : 'ghost';
        return <circle key={`g${c}`} className={cls} cx={p.x} cy={p.y} r={STONE_R * 0.62} />;
      })}
      {black.map((c) => <GoBoardStone key={`b${c}`} c={c} size={size} isBlack stoneStyle={stoneStyle} />)}
      {white.map((c) => <GoBoardStone key={`w${c}`} c={c} size={size} isBlack={false} stoneStyle={stoneStyle} />)}
      {pending && <GoBoardStone key={`${pending.color === 'B' ? 'b' : 'w'}${pending.at}`} c={pending.at} size={size} isBlack={pending.color === 'B'} stoneStyle={stoneStyle} />}
      {pending && (() => {
        const p = P(pending.at);
        return <circle className={`pending-ring pending-ring--${pending.color.toLowerCase()}`} cx={p.x} cy={p.y} r={STONE_R * 0.55} />;
      })()}
      {/* 最后一手:**圈在子上**,不是换颜色 */}
      {last && (blackSet.has(last) || white.includes(last)) && (() => { const p = P(last); return <circle className="mark" style={{ fill: 'none', stroke: onBlack(last) ? '#ffffff' : '#000000' }} cx={p.x} cy={p.y} r={STONE_R * (numbers?.[last] ? 0.82 : 0.55)} />; })()}
      {atari.map((c) => {
        const p = P(c);
        const s = STONE_R * 1.15;
        return <rect key={`a${c}`} className="atari" x={p.x - s} y={p.y - s} width={s * 2} height={s * 2} rx={4} />;
      })}
      {remove.map((c) => { const p = P(c); return <circle key={`rm${c}`} className="remove" cx={p.x} cy={p.y} r={STONE_R * 0.62} />; })}
      {hint.map((c) => { const p = P(c); return <circle key={`hi${c}`} className="hint" cx={p.x} cy={p.y} r={STONE_R * 0.62} />; })}
      {/* 空点上的记号:先垫盘色圆,再画。放在字母前面 —— 同一个点上不会两者都有。 */}
      {shapes && Object.entries(shapes).flatMap(([c, kind]) => {
        const p = P(c);
        const r = STONE_R * 0.5;
        const cls = 'shape';
        const node = kind === 'square'
          ? <rect key={`sh${c}`} className={cls} x={p.x - r} y={p.y - r} width={r * 2} height={r * 2} />
          : kind === 'circle'
            ? <circle key={`sh${c}`} className={cls} cx={p.x} cy={p.y} r={r} fill="none" />
            : kind === 'cross'
              ? (
                <g key={`sh${c}`} className={cls}>
                  <line x1={p.x - r * .7} y1={p.y - r * .7} x2={p.x + r * .7} y2={p.y + r * .7} />
                  <line x1={p.x - r * .7} y1={p.y + r * .7} x2={p.x + r * .7} y2={p.y - r * .7} />
                </g>
              )
              : (
                <polygon
                  key={`sh${c}`} className={cls}
                  points={`${p.x},${p.y - r} ${p.x - r * .866},${p.y + r * .5} ${p.x + r * .866},${p.y + r * .5}`}
                />
              );
        return [inkPad(p.x, p.y, `shp${c}`), node];
      })}
      {letters && Object.entries(letters).flatMap(([c, ch]) => {
        const p = P(c);
        return [
          inkPad(p.x, p.y, `ltp${c}`),
          <text key={`lt${c}`} className="letter" x={p.x} y={p.y} data-at={c}>{ch}</text>,
        ];
      })}
      {/* 手数号画在子上 —— 所以排在子后面。 */}
      {numbers && Object.entries(numbers).map(([c, n]) => {
        const p = P(c);
        return (
          <text
            key={`nm${c}`} className={onBlack(c) ? 'num on-b' : 'num on-w'}
            x={p.x} y={p.y} data-at={c}
            fontSize={n.length >= 3 ? 40 : undefined}
          >{n}</text>
        );
      })}
      {highlights.map((c) => {
        const p = P(c);
        const r = STONE_R * 0.6;
        return (
          <polygon
            key={`hl${c}`} className={onBlack(c) ? 'hl on-b' : 'hl on-w'} data-at={c}
            points={`${p.x},${p.y - r} ${p.x - r * .866},${p.y + r * .5} ${p.x + r * .866},${p.y + r * .5}`}
          />
        );
      })}
    </svg>
  );
}

export const GoBoardSvg = memo(GoBoardSvgImpl, areGoBoardPropsEqual);
GoBoardSvg.displayName = 'GoBoardSvg';
