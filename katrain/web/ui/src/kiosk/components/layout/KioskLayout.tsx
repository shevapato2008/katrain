import { useState } from 'react';
import { Box } from '@mui/material';
import { Outlet, useLocation, useNavigate } from 'react-router-dom';
import { KioskFrame } from '../../shell/KioskFrame';
import { KioskTopbar } from '../../shell/KioskTopbar';
import { KioskDock } from '../../shell/KioskDock';
import { dockLevelOf } from '../../shell/dockRoutes';
import { GoConsoleRail } from './GoConsoleRail';
import { leaveToLauncher } from '../../shell/boxUrls';
import EngineWarmupBanner from './EngineWarmupBanner';
import { useCompanion } from '../../../companion/CompanionContext';
import CompanionShareModal from '../game/CompanionShareModal';

/**
 * 哪些 L1 屏出左边的镜像栏。规范 §5 的判据是**「这个模块的活动会不会发生在实体盘上」**——
 * 对弈在此处显示实体盘镜像。课程首页改为全宽章节入口；训练营首页使用整幅卡片轮播，
 * 棋谱库使用随选中棋局变化的预览，因此由页面自己安排宽度和左栏。
 * ⚠️ 比的是**整条 pathname 相等**,不是前缀 —— `/kiosk/tsumego/15k` 是 L2,`dockLevelOf` 已经
 * 把它挡在外面了,但这里写成 `startsWith` 会让两条判据各说各的,而只有一条会被人记住。
 */
const RAIL_ROUTES = ['/kiosk/play'];

/**
 * 自己布局的屏。训练营首页是全宽卡片轮播；棋谱库和复盘的左栏随
 * 页面里的选中状态走，外壳拿不到那个状态，所以这些屏的
 * `.kiosk-layout-l1` 由页面自己出。外壳只负责别再往它外面套一层滚动容器
 * (那层 `<Box overflow:auto>` 会让 434 高的两栏在自己里面再滚一次)。
 */
const SELF_LAYOUT_ROUTES = ['/kiosk/tsumego', '/kiosk/kifu', '/kiosk/report', '/kiosk/settings', '/kiosk/tutorial'];

/**
 * `EngineWarmupBanner` 报的是**本地 KataGo** 的就绪状态。跨平台这几屏(`/kiosk/play/
 * cross-platform/**`)打的是**远端平台的 bot**(星阵是 REST genmove 隧道)——领地/
 * 支招/变化图同样走这条远端隧道,跟本地引擎无关。留着它会让用户合理地读成
 * 「引擎没好,我现在不能开局」,压掉不损失任何真实信息。
 * **判据只写在这一处** —— banner 自己不重复判,别处也不再判一次。
 */
const ENGINE_BANNER_SUPPRESSED_PREFIX = '/kiosk/play/cross-platform';
interface KioskLayoutProps { username?: string; accessBlocked?: boolean }

const KioskShell = ({ username, accessBlocked = false }: KioskLayoutProps) => {
  const location = useLocation();
  const navigate = useNavigate();
  const { isCompanion } = useCompanion();
  const [shareOpen, setShareOpen] = useState(false);

  // 层级**只**由 dockRoutes 的词典说了算,不由路由前缀说了算。
  // 一个真相来源:Dock 出不出、中间区 434 还是 516、主页键给不给,全从这一个数派生。
  const level = dockLevelOf(location.pathname);
  const showRail = !accessBlocked && level === 1 && RAIL_ROUTES.includes(location.pathname);
  const showEngineBanner = !accessBlocked && !location.pathname.startsWith(ENGINE_BANNER_SUPPRESSED_PREFIX);
  const aiPlayJourney = location.pathname === '/kiosk/play'
    || location.pathname.startsWith('/kiosk/play/ai/setup/')
    || location.pathname.startsWith('/kiosk/play/ai/game/');
  const localPlayJourney = location.pathname === '/kiosk/play/pvp/setup'
    || location.pathname.startsWith('/kiosk/play/pvp/local/game/');

  return (
    <KioskFrame
      level={level}
      journey={aiPlayJourney ? 'ai-play' : localPlayJourney ? 'local-play' : undefined}
      // 顶栏**无条件渲染** —— 规范 §5 防跳铁律 1:「顶栏永远占 y 0–56,任何层级、
      // 任何模块都不变高、不隐藏」。这里曾经有一个 `immersive` 开关能把它抽掉,
      // 而 `.kiosk-content` 的 `top` 是写死的 `var(--topbar-h)`(tokens.css:419)⇒
      // 抽掉顶栏**并不会把那 56px 还给内容**,只是在屏顶留一条空黑带。
      // 也就是说那个开关从来没有换来任何东西,代价却是屏上少了身份、时钟和退出口。
      // 2026-08-26 删掉,`ImmersiveContext` 一并删(它已无第二个消费者)。
      topbar={(
        <KioskTopbar
          identity={{ username }}
          // 主页键只在一级页出现(规范 §6「一级页面可在固定系统动作区显示主页入口」)。
          // 二/三级页要退的是**这一屏**,那是页控条上的返回,不是回智星盒主页。
          onHome={level === 1 ? () => (isCompanion ? navigate(`/kiosk/play${location.search}`) : leaveToLauncher()) : undefined}
          onAccount={() => navigate(`/kiosk/membership${location.search}`)}
          onCompanionShare={!isCompanion ? () => setShareOpen(true) : undefined}
        />
      )}
      dock={level === 1 ? (
        <KioskDock pathname={location.pathname} onTab={(p) => navigate(`${p}${location.search}`)} />
      ) : undefined}
      // Temporary engine startup feedback belongs to the fixed canvas overlay layer,
      // not to the permanent device-status cluster inside KioskTopbar.
      // 跨平台子树不传 —— 它报的是本地引擎,那几屏打的是远端平台,见上面的注释。
      extras={<>
        {showEngineBanner && <EngineWarmupBanner />}
        {!isCompanion && <CompanionShareModal open={shareOpen} onClose={() => setShareOpen(false)} />}
      </>}
    >
      {/* ⚠️ `.kiosk-layout-l1` 是 `grid-template-columns: 296px 680px`(tokens.css:430),
          **右栏由页面自己提供根节点** —— `<Outlet/>` 渲染出来的那一层就是第二列。
          各屏改造完之前它们的老 `<Box>` 会直接落进网格第二列、尺寸当场变成 680,
          这是**预期的中间态**;Task 7 之后各屏的根换成 `.kiosk-side`。

          没有左栏的那一支保留旧的 `<Box component="main" overflow:auto>` 外壳:
          计划写的是裸 `<Outlet/>`,但那会把**每一个**二级页的滚动容器一起抽掉,而
          `.kiosk-content` 自己是 `overflow: visible` —— 内容会溢到 Dock 上。
          本 Task 只动有左栏的那一支,一次只改一层。 */}
      {showRail ? (
        <div className="kiosk-layout-l1">
          <GoConsoleRail help={location.pathname === '/kiosk/play'} homePreview={location.pathname === '/kiosk/play'} />
          <Outlet />
        </div>
      ) : level === 1 && SELF_LAYOUT_ROUTES.includes(location.pathname) ? (
        <Outlet />
      ) : (
        <Box component="main" sx={{ height: '100%', minHeight: 0, overflow: 'auto', display: 'flex', flexDirection: 'column' }}>
          <Outlet />
        </Box>
      )}
    </KioskFrame>
  );
};

const KioskLayout = ({ username, accessBlocked = false }: KioskLayoutProps) => <KioskShell username={username} accessBlocked={accessBlocked} />;

export default KioskLayout;
