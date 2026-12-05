import { interpolate } from '../utils/interpolate';
import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from '../../hooks/useTranslation';
import { useAuth } from '../../context/AuthContext';
import { displayAccountName } from '../../features/auth/accountDisplay';
import { readActiveSession } from '../utils/activeSession';
import { API, type PlatformInfo } from '../../api';
import { PLATFORM_META, defaultPlatforms, mergePlatformStatus } from '../constants/platforms';
import { KioskScrollZone } from '../shell/KioskScrollZone';
import { KioskSecLabel } from '../shell/KioskSecLabel';
import { KioskCard } from '../shell/KioskCard';
import { Icon, type IconName } from '../shell/icons';
import { PLATFORM_MARKS } from '../constants/platformMarks';
import { useEngineReadiness } from '../context/EngineReadinessContext';
import { useCompanion } from '../../companion/CompanionContext';

// 三家平台现在各戴自己的品牌标记(`constants/platformMarks.ts`),不再用我们的图标。
//
// 原先这里有一张 `PLATFORM_ICON` 表,把星阵配成 `robot`(「引擎直连画机器人,走大厅画地球」)、
// 另两家配成地球 —— 而稿子屏 01 上三家画的都是地球,这张表已经和稿子对不上了。
// 每家戴自己的标记之后它整个失去意义,所以撤掉,只留下面那条回落:
// **查不到标记的平台用地球**(`/platforms` 多下发一家是正常事件,不能因此打白首页)。
const FALLBACK_ICON = 'globe-hemisphere-west' as const;

// 目录顺序和「少下发就补一条全 false」都上提到 `constants/platforms.ts` —— 屏 07 共读同一份。

// Compact play choices pair semantic icons with titles; platform cards retain their own marks.
function PlayChoice({ icon, title, sub, disabled, onClick }: {
  icon: IconName;
  title: string;
  sub: string;
  disabled?: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      className="kiosk-card kiosk-play-choice"
      aria-label={[title, sub].join('，')}
      title={sub}
      disabled={disabled}
      onClick={onClick}
    >
      <Icon name={icon} />
      <span className="kiosk-play-choice__title">{title}</span>
      <span className="kiosk-play-choice__description">{sub}</span>
      <Icon name="caret-right" />
    </button>
  );
}

/**
 * 屏 01 · 对弈首页 `/kiosk/play` —— L1 布局 A(镜像栏 296 + 16 + 右栏 680)。
 *
 * 这一屏**只回答「下哪一种」**:落子方式(屏幕 / 实体盘)和棋盘路数已经下沉到各自的开局设置屏,
 * 不在这儿问。左边那条镜像栏由 `KioskLayout` 渲染(`GoConsoleRail`),本文件只管右栏。
 *
 * 结构逐节对着稿子 `sample-go/go-kiosk.tmpl.html` 的 `data-screen="play"`:
 * 问候 → 继续上一局 → 人机对弈 → 人人对弈 → 跨平台对弈 → 对局历史,
 * 首页专用 `.kiosk-play-home` 将文字按钮和平台卡对齐到批准稿的紧凑布局。
 *
 * **稿子上那两条 `.secval` 没搬**(「强度档说的是对手,不是你的段位」「平台由 /platforms 返回」):
 * `.secval` 的位置按规范放的是**数据**,而这两句是写给读稿人的解释(G5)。三家一处旁注都没搬。
 *
 * **「全部对局」那张卡的副标没有数字。** 稿子写的是「6 局 · 1 局已有报告」—— 那是稿子上的
 * 示例数据,本页拿不到真数(要另开一次 `user-games` 计数请求)。**不许把示例数字当成真的印上去**,
 * 所以写成一句不含数字的实话。要数字就得先去取,已登记。
 */
const PlayPage = () => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { updateSurface } = useCompanion();
  const { user, token, isAuthenticated } = useAuth();
  const engineReadiness = useEngineReadiness();
  const resume = readActiveSession('game');
  const [platforms, setPlatforms] = useState<PlatformInfo[]>(defaultPlatforms);
  const [hour, setHour] = useState(() => new Date().getHours());

  useEffect(() => {
    const updateHour = () => setHour(new Date().getHours());
    const onVisible = () => { if (!document.hidden) updateHour(); };
    const interval = setInterval(updateHour, 60 * 60 * 1000);
    window.addEventListener('focus', updateHour);
    document.addEventListener('visibilitychange', onVisible);
    return () => {
      clearInterval(interval);
      window.removeEventListener('focus', updateHour);
      document.removeEventListener('visibilitychange', onVisible);
    };
  }, []);

  useEffect(() => {
    let current = true;
    setPlatforms(defaultPlatforms());

    // 闸挂在「登录了没有」,**不挂 token**(P16):严格盒端 SSO 里 token 恒为 null,凭据在 cookie 里。
    // 游客仍不请求 —— `/api/v1/platforms/status` 要登录(`platforms.py` 的 `get_current_user`)。
    if (isAuthenticated) {
      API.platformStatus(token).then((d) => {
        if (current) setPlatforms(mergePlatformStatus(d.platforms));
      }).catch(() => {
        if (current) setPlatforms(defaultPlatforms());
      });
    }

    return () => { current = false; };
  }, [isAuthenticated, token]);

  const [greetKey, greetZh] =
    hour < 6 ? ['Late night', '夜深了'] :
    hour < 11 ? ['Good morning', '早上好'] :
    hour < 13 ? ['Good noon', '中午好'] :
    hour < 18 ? ['Good afternoon', '下午好'] :
    ['Good evening', '晚上好'];

  const engineReady = engineReadiness === 'ready';
  const engineUnavailableSub = engineReadiness === 'warming'
    ? t('AI 引擎准备中，稍后即可开始', 'AI 引擎准备中，稍后即可开始')
    : t('AI 引擎暂未就绪，请稍后重试', 'AI 引擎暂未就绪，请稍后重试');

  return (
    <KioskScrollZone className="kiosk-play-home">
      <div className="kiosk-greet">
        <b>
          {t(greetKey, greetZh)}
          {user?.username && <>，<i>{user.username === 'guest' ? t('Guest', '访客') : displayAccountName(user, t('auth:account_label', '账号'))}</i></>}
        </b>
        <span>{t('Choose how to play', '选择对弈方式')}</span>
      </div>

      {resume && (
        <div className="kiosk-resume" data-testid="resume-game-bar">
          <span className="bar" />
          <div>
            <h4>{t('Resume last game', '继续上一局')}</h4>
            <p>{resume.label}</p>
          </div>
          <button
            type="button"
            className="kiosk-btn kiosk-btn--pill pill"
            onClick={() => {
              void updateSurface({ mode: 'go', route: resume.route, intent: 'sync_focus' });
              navigate(resume.route);
            }}
          >
            {t('Resume', '恢复')}
          </button>
        </div>
      )}

      <section className="kiosk-section">
        <KioskSecLabel
          zh={t('Play vs AI', '人机对弈')}
          value={!engineReady && <span className="kiosk-play-status" role="status">{engineUnavailableSub}</span>}
        />
        <div className="kiosk-cards">
          <PlayChoice
            icon="robot"
            title={t('Free Game', '自由对弈')}
            sub={engineReady
              ? t('Pick the strength yourself · form estimate available', '自己挑强度 · 可以看形势判断')
              : engineUnavailableSub}
            disabled={!engineReady}
            onClick={() => navigate('/kiosk/play/ai/setup/free')}
          />
          <PlayChoice
            icon="trophy"
            title={t('Ranked Game', '升降级对弈')}
            sub={engineReady
              ? t('Tier picked from your strength · analysis sealed throughout', '按棋力自动配档 · 全程封分析')
              : engineUnavailableSub}
            disabled={!engineReady}
            onClick={() => navigate('/kiosk/play/ai/setup/ranked')}
          />
        </div>
      </section>

      <section className="kiosk-section">
        <KioskSecLabel
          zh={t('Play vs Human', '人人对弈')}
          value={!isAuthenticated && (
            <span className="kiosk-play-status">{t('play:local_needs_login', '要先登录 · 下完自动存谱')}</span>
          )}
        />
        <div className="kiosk-cards">
          <PlayChoice
            icon="users"
            title={t('Local Game', '本地对局')}
            sub={
              isAuthenticated
                ? t('Two players on the same physical board', '两人在同一块实体盘上下')
                : t('play:local_needs_login', '要先登录 · 下完自动存谱')
            }
            onClick={() => navigate('/kiosk/play/pvp/setup')}
          />
          <PlayChoice
            icon="globe-hemisphere-west"
            title={t('Online Lobby', '在线大厅')}
            sub={t('Challenge others · rated queue available', '约战 · 有定级队列')}
            onClick={() => navigate('/kiosk/play/pvp/lobby')}
          />
        </div>
      </section>

      <section className="kiosk-section">
        <KioskSecLabel zh={t('Cross-Platform', '跨平台对弈')} />
        <div className="kiosk-cards">
          {platforms.map((p) => {
            const meta = PLATFORM_META[p.platform] ?? { label: p.platform, labelCn: p.platform, color: '#888' };
            // 接口未接通的平台保持不可点击，并与连接页使用同一状态文案。
            if (meta.comingSoon) {
              return (
                <KioskCard
                  key={p.platform}
                  title={t(meta.label, meta.labelCn)}
                  sub={t('Not wired up yet', '接口还没通')}
                  icon={FALLBACK_ICON}
                  mark={PLATFORM_MARKS[p.platform]}
                  soon={t('platform:no_play_yet', '暂不能对弈')}
                />
              );
            }
            // 对弈首页是平台选择的唯一入口；各平台连接后各进专页。
            const target = p.connected
              ? `/kiosk/play/cross-platform/${p.platform}`
              : `/kiosk/play/cross-platform/login/${p.platform}`;
            // Compact visible state; the accessible name retains the next step and login requirements.
            const sub = p.connected
              ? t('platform:connected_enter', '已连接 · 进入平台专页')
              : meta.login
                ? interpolate(t("{value1} · {value2} + {value3}", "{value1} · {value2} + {value3}"), { value1: t('Tap to connect', '点击登录'), value2: t(meta.login.userLabel, meta.login.userLabelCn), value3: t(meta.login.passLabel, meta.login.passLabelCn) })
                : t('Tap to connect', '点击登录');
            return (
              <KioskCard
                key={p.platform}
                title={t(meta.label, meta.labelCn)}
                sub={p.connected ? t('Connected', '已连接') : t('Tap to connect', '点击登录')}
                ariaLabel={[t(meta.label, meta.labelCn), sub].join('，')}
                icon={FALLBACK_ICON}
                mark={PLATFORM_MARKS[p.platform]}
                onClick={() => navigate(target)}
              />
            );
          })}
        </div>
      </section>

      <section className="kiosk-section">
        <KioskSecLabel zh={t('Game History', '对局历史')} />
        <div className="kiosk-cards">
          <PlayChoice
            icon="clock-counter-clockwise"
            title={t('All games', '全部对局')}
            sub={t('Every game played, with its review report', '下过的每一局,连同它的复盘报告')}
            onClick={() => navigate('/kiosk/report')}
          />
        </div>
      </section>
    </KioskScrollZone>
  );
};

export default PlayPage;
