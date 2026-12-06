// 共享外壳的样式,**全站只在这里引一次**,顺序不可换:
//   fonts.css   先声明字族,tokens.css 的 --font-* 才指得到它;
//   tokens.css  991 行几何与结构类,整份定义在 `.kiosk {}` 里(见 shell/KioskFrame.tsx);
//   go-tokens.css 给共享外壳那组「各棋类必须自行赋值」的语义色赋围棋青毡,必须在 tokens.css 之后;
//   seclabel.css 组标题;
//   icon.css     `.kiosk-icon` 包裹层(display:contents);
//   card.css     模式卡的 is-soon / .soon / .dot 三个状态(tokens.css 里没有);
//   status.css   状态格的 min-width:0 + ellipsis 两条(少了它一格能撑到 3900px 宽)。
// 后四个是**本地补的**(共享 tokens.css 里没有这些规则),必须排在 tokens.css 之后 ——
// card.css 里有一条 `.kiosk-card { position: relative }` 和 tokens.css 的 `.kiosk-card`
// 同名同权重,靠后来居上生效。
//   go-screens.css 围棋屏级类 + 共享包缺的那几条(页控条 flex 兜底)。计划写的是 Task 9,
//     实际 Task 8 就建了 —— §11「长标题不许挤到返回键」那条闸现在就要有被测对象。
//
// 引在 KioskApp.tsx 而不是 main.tsx:AppRouter 是 lazy(() => import('./kiosk/KioskApp')),
// 引在这里 CSS 就落进 kiosk 分块,galaxy 不受影响;kiosk-2d 构建里 galaxy 整条被 DCE。
import '../kiosk-shell/fonts.css';
import '../kiosk-shell/brand-font.css';
import '../kiosk-shell/tokens.css';
import '../kiosk-shell/go-tokens.css';
import '../kiosk-shell/seclabel.css';
import '../kiosk-shell/icon.css';
import '../kiosk-shell/card.css';
import '../kiosk-shell/status.css';
import '../kiosk-shell/go-screens.css';
import '../kiosk-shell/shell-redesign.css';
import '../kiosk-shell/play-redesign.css';
import '../kiosk-shell/setup-redesign.css';
import '../kiosk-shell/local-setup-redesign.css';
import '../kiosk-shell/game-redesign.css';
import '../kiosk-shell/dialog-typography.css';
import '../companion/companion.css';

import { lazy, Suspense, useEffect, useRef, useState } from 'react';
import { Routes, Route, Navigate, useLocation, useNavigate } from 'react-router-dom';
import { ThemeProvider, CssBaseline } from '@mui/material';
import { kioskTheme } from './theme';
import { KioskTypographyProvider, useKioskTypography } from './typography/KioskTypographyContext';
import { CompanionProvider, companionAppHandoffUrl, useCompanion, type CompanionFontScale, type CompanionModeId } from '../companion/CompanionContext';
import { isPrimaryBoxPort8081 } from '../companion/companionSync';
import { installKioskTextSizing } from './typography/applyTextSizing';
import { accessAllowed, kioskAccessPolicy } from '../components/auth/accessPolicy';
import { useAuth } from '../context/AuthContext';
import { isStrictBoxKiosk } from './shell/boxUrls';
import { kioskText } from './appearance/messages';
import { DEVICE_UI_FONT, useSettings } from '../context/SettingsContext';
import { useTranslation } from '../hooks/useTranslation';
import { displayAccountName } from '../features/auth/accountDisplay';
import { TsumegoProgressProvider } from '../context/TsumegoProgressContext';
import { VisionProvider } from './context/VisionContext';
import { GeometryProvider } from './context/GeometryContext';
import { EngineReadinessProvider } from './context/EngineReadinessProvider';
import PlayInputGuard from './components/vision/PlayInputGuard';
import TsumegoInputGuard from './components/vision/TsumegoInputGuard';
import KioskViewport from './components/layout/KioskViewport';
import KioskAuthGuard from './components/guards/KioskAuthGuard';
import KioskLayout from './components/layout/KioskLayout';
import LoginPage from './pages/LoginPage';
const PlayPage = lazy(() => import('./pages/PlayPage'));
const AiSetupPage = lazy(() => import('./pages/AiSetupPage'));
const PvpLocalSetupPage = lazy(() => import('./pages/PvpLocalSetupPage'));
const GamePage = lazy(() => import('./pages/GamePage'));
const GrowthPage = lazy(() => import('./pages/GrowthPage'));
const TsumegoPage = lazy(() => import('./pages/TsumegoPage'));
const TsumegoCategoriesPage = lazy(() => import('./pages/TsumegoCategoriesPage'));
const TsumegoUnitsPage = lazy(() => import('./pages/TsumegoUnitsPage'));
const TsumegoUnitListPage = lazy(() => import('./pages/TsumegoUnitListPage'));
const TsumegoProblemPage = lazy(() => import('./pages/TsumegoProblemPage'));
const ResearchPage = lazy(() => import('./pages/ResearchPage'));
import KifuPage from './pages/KifuPage';
const KifuDetailPage = lazy(() => import('./pages/KifuDetailPage'));
const KifuReportDetailPage = lazy(() => import('./pages/KifuReportDetailPage'));
const BaipuSessionRoute = lazy(() => import('./pages/BaipuSessionRoute'));
const LobbyPage = lazy(() => import('./pages/LobbyPage'));
const PvpSpectatorPage = lazy(() => import('./pages/PvpSpectatorPage'));
const SettingsPage = lazy(() => import('./pages/SettingsPage'));
const MembershipPage = lazy(() => import('./pages/membership/MembershipPage'));
const ReportsPage = lazy(() => import('./pages/ReportsPage'));
const ReportDetailPage = lazy(() => import('./pages/ReportDetailPage'));
const VisionSetupPage = lazy(() => import('./pages/VisionSetupPage'));
const PlatformLoginPage = lazy(() => import('./pages/PlatformLoginPage'));
const PlatformLobbyPage = lazy(() => import('./pages/PlatformLobbyPage'));
const GolaxyHomePage = lazy(() => import('./pages/GolaxyHomePage'));
const GolaxyPregameSetupPage = lazy(() => import('./pages/GolaxyPregameSetupPage'));
const GolaxySpectatorPage = lazy(() => import('./pages/GolaxySpectatorPage'));
const PlatformEngineSetupPage = lazy(() => import('./pages/PlatformEngineSetupPage'));
const TutorialCategoriesPage = lazy(() => import('./pages/TutorialCategoriesPage'));
const TutorialBooksPage = lazy(() => import('./pages/TutorialBooksPage'));
const TutorialSectionPage = lazy(() => import('./pages/TutorialSectionPage'));
const OgsCourseHomePage = lazy(() => import('./pages/OgsCourseHomePage'));
const OgsCourseChapterPage = lazy(() => import('./pages/OgsCourseChapterPage'));
const OgsCourseExercisePage = lazy(() => import('./pages/OgsCourseExercisePage'));
const OgsCourseVideoPage = lazy(() => import('./pages/OgsCourseVideoPage'));

const PreserveSearchNavigate = ({ to }: { to: string }) => {
  const { search } = useLocation();
  return <Navigate to={`${to}${search}`} replace />;
};

const LegacyPlatformLobbyRedirect = () => {
  const { search } = useLocation();
  const params = new URLSearchParams(search);
  const target = params.get('platform') === 'ogs'
    ? '/kiosk/play/cross-platform/ogs' : '/kiosk/play';
  const companion = params.get('companion');
  return <Navigate to={companion ? `${target}?companion=${encodeURIComponent(companion)}` : target} replace />;
};

export const KioskRoutes = () => {
  const { user, status, isAuthenticated, isGuest } = useAuth();
  const { pathname } = useLocation();
  const accessPolicy = kioskAccessPolicy(pathname);
  const accessBlocked = Boolean(accessPolicy && !accessAllowed(status, isAuthenticated, isGuest, accessPolicy.realAccount));
  const { t } = useTranslation();
  // The shared zero-persistence guest account has literal username "guest";
  // never surface that raw string in the header — show the localized label.
  const headerUsername = status === 'checking' ? t('auth:checking_identity', '身份确认中')
    : status === 'unavailable' ? t('auth:unavailable_identity', '身份待确认')
    : user?.username === 'guest' ? t('Guest', '访客') : user ? displayAccountName(user, t('auth:account_label', '账号')) : undefined;

  return (
    <Suspense fallback={null}><Routes>
      {/* Public */}
      <Route path="login" element={<LoginPage />} />

      {/* 🔴 **布局在守卫外面,守卫只包一部分路由。** Fan 2026-08-28 亲裁:
          「把 KioskAuthGuard 从自由对弈那几条路由上摘掉,其余(升降级、大厅、设置)保持。」

          在此之前守卫包着**除登录页外的全部** kiosk 路由 —— 于是服务端(develop 的
          `feature/guest-free-play`)明明已经放行无人认领的会话,盒上的人却连那一屏都到不了。

          **为什么布局必须挪到守卫外面**:不挪的话游客那几屏就没有顶栏和 Dock,
          而规范 §5 防跳铁律 1 写死「顶栏永远占 y 0–56,任何层级、任何模块都不变高、不隐藏」。
          `username` 本来就是可选的(`KioskLayoutProps`),游客态传 undefined 即可。

          **摘出来的只有自由对弈那条链的三屏**,一条不多:
            play                     入口枢纽 —— 不摘它游客哪儿也去不了(index 重定向到它)
            play/ai/setup/:mode      开局设置
            play/ai/game/:sessionId  对局屏
          ⚠️ 后两条**两种对弈共用**,不能按路径分:
            · `:mode` 也匹配 `ranked` ⇒ 升降级的门补在**页面里**(AiSetupPage 那一支:
              未登录直接说「需要登录」并给入口),不是靠路由。
            · 对局屏也承载升降级局 ⇒ 游客拿到一个升降级的 session_id 也打不开,
              **挡它的是服务端**(`guard_session_reader`:有主人的会话要求「是这局的参与者」),
              不是这一层。前端少一道门不等于后端少一道。
          `*` 兜底也必须在守卫外面:留在里面的话,游客输一个不存在的路径会连兜底都匹配不到。 */}
      <Route element={<KioskLayout username={headerUsername} accessBlocked={accessBlocked} />}>
        <Route index element={<PreserveSearchNavigate to="play" />} />

        {/* --- 游客可达:自由对弈那条链 --- */}
        <Route path="play" element={<PlayPage />} />
        <Route path="play/cross-platform" element={<PreserveSearchNavigate to="/kiosk/play" />} />
        <Route path="play/ai/setup/:mode" element={<AiSetupPage />} />
        <Route path="play/ai/game/:sessionId" element={<PlayInputGuard><GamePage /></PlayInputGuard>} />

        {/* --- 其余一律仍需登录 --- */}
        <Route element={<KioskAuthGuard />}>

          {/* 对局屏。Task 4 之前这四条在 KioskLayout **外面**,所以对局屏连顶栏都没有 ——
              而规范 §5 防跳铁律 1 写死「顶栏永远占 y 0–56,任何层级、任何模块都不变高、
              不隐藏」。挪进来之后 `dockLevelOf` 把它们判成 2 级:有顶栏、没 Dock、
              中间区 516 高,正是对局屏该有的样子。
              ⚠️ 2026-08-23:这四条从 `PhysicalBoardGuard requireRecognition` 换成
              `PlayInputGuard` —— 它在里面套的**就是**那道守卫,只多问一句「这一局是不是
              选了下在屏幕上」。开局设置屏那颗「屏幕 / 实体盘」不接到这儿的话,人选了屏幕
              进来还是被推去标定工作台,开关只做了半截。偏好默认开 ⇒ 对现有行为零影响。
              **不要退回裸的 `PhysicalBoardGuard`。** */}
          {/* Local recovery stays inside GamePage so geometry loss cannot unmount the original session. */}
          <Route path="play/pvp/local/game/:sessionId" element={<GamePage />} />
          <Route path="play/pvp/room/:sessionId" element={<PlayInputGuard><GamePage /></PlayInputGuard>} />
          <Route path="play/cross-platform/engine/game/:sessionId" element={<PlayInputGuard><GamePage engineMode /></PlayInputGuard>} />
          <Route path="play/cross-platform/game/:sessionId" element={<PlayInputGuard><GamePage /></PlayInputGuard>} />

          <Route path="play/pvp/setup" element={<PvpLocalSetupPage />} />
          <Route path="play/pvp/lobby" element={<LobbyPage />} />
          <Route path="play/pvp/watch/:sessionId" element={<PvpSpectatorPage />} />
          <Route path="play/cross-platform/login/:platform" element={<PlatformLoginPage />} />
          <Route path="play/cross-platform/lobby" element={<LegacyPlatformLobbyRedirect />} />
          <Route path="play/cross-platform/golaxy" element={<GolaxyHomePage />} />
          <Route path="play/cross-platform/golaxy/setup/:mode" element={<GolaxyPregameSetupPage />} />
          <Route path="play/cross-platform/golaxy/spectate/:roomId" element={<GolaxySpectatorPage />} />
          <Route path="play/cross-platform/ogs" element={<PlatformLobbyPage />} />
          <Route path="play/cross-platform/engine/:platform" element={<PlatformEngineSetupPage />} />
          {/* Tsumego — 5-level navigation (static `problem`/`all` win over dynamic params in v6 best-match) */}
          <Route path="tsumego" element={<TsumegoPage />} />
          {/* ⚠️ 2026-09-14(T9):不再裸套 `PhysicalBoardGuard`。做题的实体开关默认关,
              屏幕做题的人不该被标定台挡住 —— 和对弈那四条换成 `PlayInputGuard` 是同一件事。
              **不要退回裸的 `PhysicalBoardGuard`。** */}
          <Route path="tsumego/problem/:problemId" element={<TsumegoInputGuard><TsumegoProblemPage /></TsumegoInputGuard>} />
          <Route path="tsumego/:level" element={<TsumegoCategoriesPage />} />
          <Route path="tsumego/:level/:category" element={<TsumegoUnitsPage />} />
          {/* 错题页(T1):屏 13 同一副骨架,题从「这一类里试过、还没做对的」来。
              静态段 `wrong` 在 v6 最佳匹配里本来就赢过 `:unit`,放在前面是给人读的。 */}
          <Route path="tsumego/:level/:category/wrong" element={<TsumegoUnitListPage set="wrong" />} />
          <Route path="tsumego/:level/:category/:unit" element={<TsumegoUnitListPage />} />
          {/* ⚠️ research 这一条**下了 Dock 但路由照旧存在**(规范 §3:研究并进复盘)。
              `baipu` 这一条 2026-09-14 改成重定向:它原来挂的 `BaipuListPage` 是 7 月的选谱页,
              没有页控条、不在 Dock 词典里 ⇒ 盒上进去就出不来,而摆谱屏的返回 / 退出 / 完成、
              屏 15「摆到实体盘」、屏 23「去摆谱」全都指着它。选谱早被屏 15 棋谱列表 + 屏 16 详情取代
              (稿子屏 15 注释:「摆到实体盘」和「导入 SGF」进的是同一条摆谱流程),
              所以删页,留一条重定向接住旧链接。
              直播**不在 kiosk 上**:Fan 2026-09-22 裁定 kiosk 端删掉整个直播模块,只在 galaxy 保留。
              旧地址 `/kiosk/live*` 落到下面的 `*` 兜底(→ 对弈),不另留重定向。 */}
          <Route path="research" element={<ResearchPage />} />
          <Route path="kifu" element={<KifuPage />} />
          <Route path="kifu/:kifuId" element={<KifuReportDetailPage />} />
          <Route path="kifu/:kifuId/replay" element={<KifuDetailPage />} />
          <Route path="baipu" element={<PreserveSearchNavigate to="/kiosk/kifu" />} />
          <Route path="baipu/session/:source" element={<BaipuSessionRoute />} />
          <Route path="report" element={<ReportsPage />} />
          <Route path="report/:taskId" element={<ReportDetailPage />} />
          {/* 成长(屏 22)。**Dock 第五项**,一级页 ⇒ 路径必须与 `DOCK_TABS` 里那条**全等**
              (`dockLevelOf` 是全等比较,差一个尾斜杠就掉成 L2、中间区从 434 变 516)。 */}
          <Route path="growth" element={<GrowthPage />} />
          {/* OGS 互动课是课程入口；原有只读教材保留在 /library 与分类深链。 */}
          <Route path="tutorial" element={<OgsCourseHomePage />} />
          <Route path="tutorial/chapter/:chapterId" element={<OgsCourseChapterPage />} />
          <Route path="tutorial/lesson/:lessonId" element={<OgsCourseExercisePage />} />
          <Route path="tutorial/lesson/:lessonId/videos" element={<OgsCourseVideoPage />} />
          <Route path="tutorial/library" element={<TutorialCategoriesPage />} />
          <Route path="tutorial/:category" element={<TutorialBooksPage />} />
          <Route path="tutorial/section/:sectionId" element={<TutorialSectionPage />} />
          <Route path="vision/setup" element={<VisionSetupPage />} />
          <Route path="settings" element={<SettingsPage />} />
          <Route path="membership" element={<MembershipPage />} />
        </Route>

        {/* 兜底在守卫**外面**:留在里面的话,游客输一个不存在的路径连它都匹配不到
            (守卫会先把整棵子树换成 `<Navigate to="/kiosk/login">`),屏上是白的。 */}
        <Route path="*" element={<PreserveSearchNavigate to="play" />} />
      </Route>
    </Routes></Suspense>
  );
};

function KioskTypographyGate({ children }: { children: React.ReactNode }) {
  const { loading } = useKioskTypography();
  useEffect(() => {
    if (!loading) return installKioskTextSizing();
  }, [loading]);
  if (loading) return <div data-testid="kiosk-typography-loading" style={{ position: 'fixed', inset: 0, background: '#0f1416' }} />;
  return children;
}

const FONT_SCALES: readonly { scale: CompanionFontScale; shortLabel: string; label: string }[] = [
  { scale: 20, shortLabel: '标准', label: '标准 20px' },
  { scale: 24, shortLabel: '大字', label: '大字 24px' },
  { scale: 28, shortLabel: '特大', label: '特大 28px' },
];

function CompanionChrome({
  onGoReady,
  goAvailable,
}: {
  onGoReady: () => void;
  goAvailable: boolean;
}) {
  const {
    isCompanion,
    fontScale,
    setFontScale,
    modes,
    switchMode,
    launcherStatus,
    switchingMode,
    switchError,
    wsConnected,
  } = useCompanion();
  const [drawerOpen, setDrawerOpen] = useState(false);

  if (!isCompanion) return null;

  const activeMode = launcherStatus?.active_mode ?? (goAvailable ? 'go' : 'idle');

  const handleModeClick = async (modeId: CompanionModeId) => {
    const ok = await switchMode(modeId);
    if (ok && modeId === 'go') {
      onGoReady();
    } else if (ok && typeof window !== 'undefined') {
      window.location.assign(companionAppHandoffUrl(modeId));
    }
    setDrawerOpen(false);
  };

  return (
    <>
      <div className="companion-toolbar" data-testid="companion-toolbar">
        <div className="companion-toolbar__group">
          <button
            type="button"
            className="companion-toolbar__btn companion-toolbar__btn--primary"
            aria-label="切换棋类模式"
            aria-expanded={drawerOpen}
            onClick={() => setDrawerOpen(open => !open)}
          >
            <span>
              切换棋类<span className="companion-btn-ext">模式</span>
            </span>
          </button>
          <span className="companion-toolbar__status">
            <span className="companion-toolbar__status-label">当前：</span>
            {modes.find(m => m.id === activeMode)?.label ?? (activeMode === 'idle' ? '桌面待机' : activeMode)}
            {wsConnected ? ' · 已同步' : ''}
          </span>
        </div>
        <div className="companion-toolbar__group companion-toolbar__fonts" role="group" aria-label="适老字号">
          {FONT_SCALES.map(({ scale, shortLabel, label }) => (
            <button
              key={scale}
              type="button"
              className="companion-toolbar__btn"
              aria-label={label}
              aria-pressed={fontScale === scale}
              onClick={() => setFontScale(scale)}
            >
              <span>
                {shortLabel}
                <span className="companion-btn-ext"> {scale}px</span>
              </span>
            </button>
          ))}
        </div>
      </div>
      {drawerOpen && (
        <section className="companion-mode-drawer" aria-label="棋类模式切换">
          {switchError && <p role="alert">{switchError}</p>}
          <div className="companion-mode-grid">
            {modes.map(mode => (
              <button
                key={mode.id}
                type="button"
                className="companion-mode-card"
                aria-current={activeMode === mode.id ? 'true' : undefined}
                disabled={switchingMode !== null}
                onClick={() => { void handleModeClick(mode.id); }}
              >
                <strong>{mode.label} · {mode.enLabel}</strong>
                <span>{switchingMode === mode.id ? '正在切换…' : mode.description}</span>
              </button>
            ))}
          </div>
        </section>
      )}
    </>
  );
}

const LANDING_ROUTES = new Set(['/', '/kiosk', '/kiosk/', '/kiosk/play', '/kiosk/play/']);

export function CompanionSurfaceSync() {
  const { isCompanion, clientId, activeSurface, surfaceHydrated } = useCompanion();
  const location = useLocation();
  const navigate = useNavigate();
  const baselineSeqRef = useRef<number | null>(null);
  const lastAppliedSeqRef = useRef<number | null>(null);

  useEffect(() => {
    if (!surfaceHydrated) return;

    const seq = activeSurface.surface_seq;
    const targetRoute = activeSurface.route;
    const validRoute = Boolean(targetRoute && targetRoute.startsWith('/kiosk/'));
    const buildTargetUrl = (route: string) => {
      if (!isCompanion) return route;
      const params = new URLSearchParams(location.search);
      params.set('companion', '1');
      return `${route}?${params.toString()}`;
    };

    if (baselineSeqRef.current === null) {
      baselineSeqRef.current = seq;
      lastAppliedSeqRef.current = seq;
      if (seq > 0 && validRoute && isCompanion && LANDING_ROUTES.has(location.pathname) && targetRoute !== location.pathname) {
        navigate(buildTargetUrl(targetRoute), { replace: true });
      }
      return;
    }

    if (lastAppliedSeqRef.current === seq) return;
    lastAppliedSeqRef.current = seq;

    if (seq <= 0 || !validRoute) return;
    if (activeSurface.origin_client_id && activeSurface.origin_client_id === clientId) {
      return;
    }
    if (targetRoute === location.pathname) {
      return;
    }

    const isPeerTransition =
      activeSurface.intent === 'game_start' || activeSurface.intent === 'mode_switch';
    if (isCompanion) {
      if (LANDING_ROUTES.has(location.pathname) || isPeerTransition) {
        navigate(buildTargetUrl(targetRoute));
      }
    } else if (isPrimaryBoxPort8081() && isPeerTransition) {
      navigate(buildTargetUrl(targetRoute));
    }
  }, [
    surfaceHydrated,
    activeSurface.surface_seq,
    activeSurface.route,
    activeSurface.origin_client_id,
    activeSurface.intent,
    clientId,
    isCompanion,
    location.pathname,
    location.search,
    navigate,
  ]);

  return null;
}

function KioskAppContent() {
  const { language, setLanguage, deviceAppearance, appearanceLoading, appearanceError, refreshAppearance } = useSettings();
  const { isCompanion, fontScale, modes, switchMode, launcherStatus, switchingMode, switchError } = useCompanion();

  useEffect(() => {
    // Non-strict kiosks retain their local Chinese-market default. Strict Box
    // startup waits for the wizard authority below and never persists a choice.
    if (!isStrictBoxKiosk && !localStorage.getItem('katrain_language')) {
      setLanguage('cn');
    }
  }, [setLanguage]);

  // Kiosk tab title — scoped to kiosk routes so galaxy's shared index.html title is untouched.
  useEffect(() => {
    document.title = '智星盒 StellaBox';
  }, []);

  const launcherActiveMode = launcherStatus?.active_mode ?? null;
  const nonGoLauncherActive = isCompanion && launcherActiveMode !== null && launcherActiveMode !== 'go';

  if (nonGoLauncherActive || (isStrictBoxKiosk && !deviceAppearance)) {
    if (isCompanion) {
      const activeMode = launcherActiveMode ?? 'idle';
      const activeModeLabel = modes.find(m => m.id === activeMode)?.label ?? (activeMode === 'idle' ? '桌面待机' : activeMode);
      return (
        <div
          className="kiosk kiosk--companion"
          data-testid="companion-non-go-hub"
          data-companion-font={String(fontScale)}
        >
          <CompanionChrome onGoReady={refreshAppearance} goAvailable={false} />
          <main className="companion-hub" role={appearanceError ? 'alert' : 'status'}>
            <h1>智星盒伴侣 · 模式控制</h1>
            <p>
              {activeMode === 'go'
                ? kioskText(language, appearanceError ? 'settingsError' : 'settingsLoading')
                : `盒子当前处于「${activeModeLabel}」模式，可在此切换到围棋或其它棋类。`}
            </p>
            {switchError && <p role="alert">{switchError}</p>}
            <div className="companion-mode-grid">
              {modes.map(mode => (
                <button
                  key={mode.id}
                  type="button"
                  className="companion-mode-card"
                  aria-current={activeMode === mode.id ? 'true' : undefined}
                  disabled={switchingMode !== null}
                  onClick={() => {
                    void switchMode(mode.id).then((ok) => {
                      if (ok && mode.id === 'go') {
                        refreshAppearance();
                      } else if (ok && typeof window !== 'undefined') {
                        window.location.assign(companionAppHandoffUrl(mode.id));
                      }
                    });
                  }}
                >
                  <strong>{mode.label} · {mode.enLabel}</strong>
                  <span>{switchingMode === mode.id ? '正在切换…' : mode.description}</span>
                </button>
              ))}
            </div>
            <div style={{ display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
              {(activeMode === 'xiangqi' || activeMode === 'chess' || activeMode === 'gomoku' || activeMode === 'hermes') && (
                <button
                  type="button"
                  className="companion-toolbar__btn companion-toolbar__btn--primary"
                  onClick={() => {
                    if (typeof window !== 'undefined') {
                      window.location.assign(companionAppHandoffUrl(activeMode as CompanionModeId));
                    }
                  }}
                >
                  进入{activeModeLabel}大屏
                </button>
              )}
              <button
                type="button"
                className="companion-toolbar__btn companion-toolbar__btn--primary"
                onClick={refreshAppearance}
                disabled={appearanceLoading}
              >
                {kioskText(language, 'retry')}
              </button>
            </div>
          </main>
        </div>
      );
    }
    return <main className="kiosk-appearance-state" role={appearanceError ? 'alert' : 'status'}>
      <p>{kioskText(language, appearanceError ? 'settingsError' : 'settingsLoading')}</p>
      {appearanceError && <button onClick={refreshAppearance}>{kioskText(language, 'retry')}</button>}
    </main>;
  }

  return (
    <KioskTypographyProvider language={language} deviceFont={isStrictBoxKiosk && deviceAppearance ? DEVICE_UI_FONT[deviceAppearance.font] : undefined}>
      <ThemeProvider theme={kioskTheme}>
        <CssBaseline />
        <CompanionSurfaceSync />
        <CompanionChrome onGoReady={refreshAppearance} goAvailable />
        {isStrictBoxKiosk && appearanceError && <aside className="kiosk-appearance-refresh" role="alert">
          {kioskText(language, 'settingsError')} <button disabled={appearanceLoading} onClick={refreshAppearance}>{kioskText(language, 'retry')}</button>
        </aside>}
        <KioskTypographyGate>
          <VisionProvider>
            <GeometryProvider>
              <TsumegoProgressProvider>
                {/* 承重的视口盒子(画布的包含块、登录页的高度来源)—— 见 KioskViewport 头注。 */}
                <KioskViewport>
                  <EngineReadinessProvider>
                    <KioskRoutes />
                  </EngineReadinessProvider>
                </KioskViewport>
              </TsumegoProgressProvider>
            </GeometryProvider>
          </VisionProvider>
        </KioskTypographyGate>
      </ThemeProvider>
    </KioskTypographyProvider>
  );
}

const KioskApp = () => (
  <CompanionProvider>
    <KioskAppContent />
  </CompanionProvider>
);

export default KioskApp;
