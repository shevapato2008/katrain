import { displayGamePlayerName } from '../../../features/auth/accountDisplay';
import { presentActiveReport, presentReportTier, type ReportGameStatus } from '../../../features/report/reportModel';
import { reportPlatformLabel } from '../../../features/report/reportOrigin';
import type { UserGameSummary } from '../../../api/userGamesApi';
import { isRankedGameType } from '../../../features/aiLadder/gameType';
import { interpolate } from '../../utils/interpolate';
import { withRank } from '../../../utils/rank';
import type { RequestFailureKind } from '../../../utils/requestFailure';

export type TFn = (key: string, fallback?: string) => string;

/**
 * 这一局是不是**下出来的**(人机 / 本地两人 / 在线人人)。
 *
 * 只有对弈局才有「没下完」这回事:没有 `result` 就是中途退出了。
 * 导入的 SGF、棋谱库、研究存档**本来就可能不带结果**(SGF 没写 `RE`)——
 * 那是「谱里没写」,不是「没下完」,不能拿对弈局的口径去念、更不能因此不给报告(P14)。
 */
export function isPlaySource(source: string | null | undefined): boolean {
  return source === 'play_ai' || source === 'play_local' || source === 'play_human';
}

/**
 * 「目 / 子」。**不复用 `resultTranslation` 里那个** —— 它缺省返回空字符串,而
 * `t(key, '')` 在翻译表没加载时会退回 **key 本身**,屏上就出现「负 6.5result:points_zi」
 * (2026-08-23 四图里真的出现过)。缺省值必须是能直接上屏的字。
 */
function pointsUnit(rules: string | null | undefined, t: TFn): string {
  const r = (rules || '').toLowerCase();
  if (r === 'chinese' || r === 'cn') return t('result:points_zi', '子');
  if (r === 'japanese' || r === 'jp' || r === 'korean' || r === 'ko') return t('result:points_moku', '目');
  return '';
}

/**
 * 屏 19「历史对局」每一行怎么念。**纯函数,单测在 `reviewPresentation.test.ts`** ——
 * 这些判断全是「这一局是什么」的推断,错了屏上看不出来(一句通顺的中文说的是另一局),
 * 只能靠断言钉。
 */

/**
 * 这一局里哪一方是「你」。
 *
 * 判据优先核对服务端写下来的执色(`user_color`)或存谱座位名/展示名,不靠瞎猜。
 * 当 `user_color` 存在时,只有在当前登录账号匹配对应座位(或座位仅为未具名占位符
 * `User`/`You`/空串)时才认成「你」;若传入别的用户名且该座位另有具体棋手名,
 * 仍返回 `null`。
 *
 * **两类局没有「你」,而且它们在这台盒子上真会出现**:
 *   `play_local` —— 两个人面对面下的,两边都是你,没有单一视角;
 *   `import` / `kifu_library` —— 别人下的谱。
 * 这时候返回 `null`,**不许挑一方冒充你** —— 「你(黑)中盘负」写在一局你没下过的棋上,
 * 是这一屏最容易犯、也最难被发现的错。
 */
export function yourColor(game: UserGameSummary, username?: string | null): 'B' | 'W' | null {
  if (game.source !== 'play_ai' && game.source !== 'play_human') return null;
  if (!username) return null;
  const matchesSeat = (color: 'B' | 'W') => {
    const raw = color === 'B' ? game.player_black : game.player_white;
    const disp = color === 'B' ? game.display_player_black : game.display_player_white;
    return raw === username || Boolean(disp && disp === username);
  };
  if (game.user_color === 'B' || game.user_color === 'W') {
    if (matchesSeat(game.user_color)) return game.user_color;
    const rawSeat = (game.user_color === 'B' ? game.player_black : game.player_white)?.trim() ?? '';
    if (!rawSeat || rawSeat === 'User' || rawSeat === 'You') return game.user_color;
    return null;
  }
  if (matchesSeat('B')) return 'B';
  if (matchesSeat('W')) return 'W';
  return null;
}

const seat = (game: UserGameSummary, color: 'B' | 'W') => ({
  name: displayGamePlayerName(game, color, ''),
  rank: color === 'B' ? game.black_rank : game.white_rank,
});

/**
 * 「AI · 6级」。等级走 `withRank` 本地化 —— 库里存的是语言中性的 "6k"/"3d"
 * (服务端的 i18n 语言是进程全局的,写库时格式化会把别人的语言记下来,而且事后
 * 再也转不回去),所以显示这一步必须自己转成级/段。导入棋谱的自由文本等级原样透出。
 */
function opponentLabel(game: UserGameSummary, mine: 'B' | 'W' | null, t: TFn): string | null {
  if (!mine) return null;
  const other = seat(game, mine === 'B' ? 'W' : 'B');
  if (!other.name) return null;
  return withRank(other.name, other.rank, t);
}

/** 行首那颗子的颜色。没有「你」的局用黑白各半 —— 拿黑或白顶替等于替它选了一方。 */
export function rowDisc(mine: 'B' | 'W' | null): 'b' | 'w' | 'rnd' {
  return mine === 'B' ? 'b' : mine === 'W' ? 'w' : 'rnd';
}

/**
 * 行的标题。**计分局必须认得出来** —— 它和自由对弈进的是同一条复盘线、同一份报告,
 * 区别只在这一局算不算分(国象 2026-07-28 拍板,写在 `sample-chess` 的注释里)。
 * 长成一个样的话,回头看「我那盘定段赛下得怎么样」就找不着了。
 */
export function rowTitle(game: UserGameSummary, mine: 'B' | 'W' | null, t: TFn): string {
  if (game.source === 'kifu_library') {
    return game.event || game.title || t('review:row_library', '棋谱库');
  }
  if (game.source === 'import') {
    const name = game.title || game.event;
    return name ? `${t('review:row_import', '导入的棋谱')} · ${name}` : t('review:row_import', '导入的棋谱');
  }
  if (game.source === 'play_local') {
    // 屏 04 承诺「名字留空就不编名字」(P12/P15)⇒ 两个名字都空时照稿子写「未记名」。
    // 只看**有没有**名字,不把名字念出来:两人对局没有「对手」,念一个就是替它选了一方。
    const named = [game.player_black, game.player_white].some((name) => Boolean(name?.trim()));
    return named
      ? t('review:row_local', '本地对局 · 两人')
      : t('review:row_local_unnamed', '本地对局 · 未记名');
  }
  if (game.source === 'research') {
    // galaxy 研究页存下来的局面(`galaxy/pages/ResearchPage.tsx` 存盘时 `source: 'research'`)。
    // 以前落到最后那一支,被念成「人机对弈」。
    const name = game.title || [displayGamePlayerName(game, 'B', ''), displayGamePlayerName(game, 'W', '')].filter(Boolean).join(' — ');
    return name ? `${t('review:row_research', '研究存档')} · ${name}` : t('review:row_research', '研究存档');
  }
  const platform = reportPlatformLabel(game, t);
  if (platform) return platform;
  // 判不出「你」的时候没有「对手」可言,退回两个名字并排 —— 不挑一方当对手。
  const opponent = opponentLabel(game, mine, t)
    || [displayGamePlayerName(game, 'B', ''), displayGamePlayerName(game, 'W', '')].filter(Boolean).join(' — ');
  if (isRankedGameType(game.game_type)) {
    return opponent
      ? `${t('review:row_ranked', '升降级对弈')} · ${opponent}`
      : t('review:row_ranked', '升降级对弈');
  }
  if (game.source === 'play_human') {
    return opponent ? `${t('review:row_human', '人人对弈')} · ${opponent}` : t('review:row_human', '人人对弈');
  }
  return opponent ? `${t('review:row_vs', 'vs')} ${opponent}` : t('review:row_ai', '人机对弈');
}

/** Keep the game mode visible on history cards, even when the SGF also has a title or event. */
export function historyCardTitle(game: UserGameSummary, mine: 'B' | 'W' | null, t: TFn): string {
  if (game.source === 'import' || game.source === 'kifu_library' || game.source === 'research') return game.event || game.title || rowTitle(game, mine, t);
  const platform = reportPlatformLabel(game, t);
  if (platform) return platform;
  if (isRankedGameType(game.game_type)) return t('review:row_ranked', '升降级对弈');
  if (game.source === 'play_local' || game.source === 'play_human') return t('review:row_human', '人人对弈');
  if (game.source === 'play_ai') {
    return game.game_type === 'free' ? t('play:vs_ai_free', '自由对弈') : t('review:row_ai', '人机对弈');
  }
  return game.event || game.title || rowTitle(game, mine, t);
}

/** On the history card, put the winning method before 胜 without changing other report views. */
export function historyResult(game: UserGameSummary, t: TFn): string {
  const result = outcomeLine(game, null, t);
  const chineseWin = result.match(/^([黑白])胜\s*(.+)$/);
  return chineseWin ? `${chineseWin[1]}${chineseWin[2].replace(/\s+/g, '')}胜` : result;
}

/**
 * 「你(黑)中盘负」/「黑中盘胜」/「下到第 22 手就退出了」。
 *
 * **对弈局**没有 `result` 就是没下完;别的来源没有结果是谱里没写。
 */
export function outcomeLine(game: UserGameSummary, mine: 'B' | 'W' | null, t: TFn): string {
  const raw = (game.result || '').trim();
  if (!raw) {
    if (!isPlaySource(game.source)) return t('review:no_result_line', '谱里没写结果');
    return interpolate(t('review:unfinished_line', '下到第 {n} 手就退出了'), { n: game.move_count });
  }
  // SGF 的 `Void` = 不判胜负。今天只由星阵人机局写进来(AI 停手或认输,本终端分不出是哪种,
  // server.py `_record_platform_engine_game`)。规范里有定义的值,照它的意思念,不算猜。
  /* **另铸一个键,不复用 `review:no_result_line`。** 那个 msgid 在 cn PO 里说的是
     「谱里没写结果」—— 和这里要说的「判了,判的是不分胜负」是两件事。
     `t()` 是翻译表赢,复用的话屏上会把 `Void` 念成「谱里没写结果」。 */
  if (/^void$/i.test(raw)) return t('review:void_result', '这盘没有判出胜负');
  const m = raw.match(/^([BW])\+(.+)$/i);
  if (!m) return raw;                       // 后端存了别的写法就原样念,不猜
  const winner = m[1].toUpperCase() as 'B' | 'W';
  const detail = m[2];
  const win = t('review:win', '胜');
  const lose = t('review:lose', '负');
  const colorZh = (c: 'B' | 'W') => (c === 'B' ? t('review:black', '黑') : t('review:white', '白'));

  let by: string | null = null;             // 中盘 / 超时 / 弃权
  if (/^R(esign(ation)?)?$/i.test(detail)) by = t('review:by_resign', '中盘');
  else if (/^T(ime)?$/i.test(detail)) by = t('review:by_time', '超时');
  else if (/^F(orfeit)?$/i.test(detail)) by = t('review:by_forfeit', '弃权');

  const pts = parseFloat(detail);
  // 「6.5 子」中间那个空格是稿子上的写法;规则给不出单位时不留一个悬空的空格。
  const points = by == null && !Number.isNaN(pts)
    ? [String(pts), pointsUnit(game.rules, t)].filter(Boolean).join(' ')
    : null;

  if (mine) {
    const verb = winner === mine ? win : lose;
    const who = `${t('review:you', '你')}(${colorZh(mine)})`;
    if (by) return `${who}${by}${verb}`;                    // 你(黑)中盘负
    if (points) return `${who}${verb} ${points}`;           // 你(白)负 6.5 目
    return `${who}${verb}`;
  }
  if (by) return `${colorZh(winner)}${by}${win}`;           // 黑中盘胜
  if (points) return `${colorZh(winner)}${win} ${points}`;  // 白胜 2.5 目
  return `${colorZh(winner)}${win}`;
}

export type RowState =
  /** `taskIds` 按档给全 —— 两档都跑完时**没有唯一宾语**,行尾得拆成两个键。 */
  | { kind: 'analyzed'; taskId: number; taskIds: readonly { tier: 'normal' | 'deep'; id: number }[] }
  | { kind: 'running'; taskId: number; analyzed: number; total: number }
  | { kind: 'partial'; taskId: number; analyzed: number; total: number }
  | { kind: 'failed'; taskId: number }
  | { kind: 'unanalyzed' }
  | { kind: 'unfinished' };

/** Failed frontiers remain visible; paid retry uses refund and fresh authorization, not implied continuation. */
export function rowState(game: UserGameSummary, state: ReportGameStatus): RowState {
  const normal = presentReportTier(state, 'normal', game.move_count);
  const deep = presentReportTier(state, 'deep', game.move_count);
  const tiers = [deep, normal];
  const active = presentActiveReport(state, game.move_count);
  if (active) {
    return { kind: 'running', taskId: active.task!.id, analyzed: active.analyzed, total: active.total };
  }
  const done = tiers.find(tier => tier.viewable);
  if (done) {
    const taskIds = [normal, deep].filter(tier => tier.viewable)
      .map(tier => ({ tier: tier.tier, id: tier.task!.id }));
    return { kind: 'analyzed', taskId: done.task!.id, taskIds };
  }
  const failed = tiers.find(tier => tier.status === 'failed');
  if (failed) {
    return failed.analyzed > 0
      ? { kind: 'partial', taskId: failed.task!.id, analyzed: failed.analyzed, total: failed.total }
      : { kind: 'failed', taskId: failed.task!.id };
  }
  // 「未终局」只给对弈局(P14)。它挡的是「半局的报告 + 离线算完再回去接着下」那条通道,
  // 导入的谱、棋谱库、研究存档没有「回去接着下」这回事 —— 没写结果照样能分析。
  if (game.result || !isPlaySource(game.source)) return { kind: 'unanalyzed' };
  return { kind: 'unfinished' };
}

/**
 * 请求失败时屏上那半句「为什么」。**不印后端原文**:以前屏 20 写「未找到复盘。」,
 * 下面直接是 `Request failed 503: {"detail":"Remote server unavailable"}`,用户看不懂,
 * 也看不出是网络的事(2026-09-14 调研 N24)。
 *
 * 分不出原因(`other`)时返回空串,**不编一个原因**:「稍后再试」对一个永久的 409 是假话。
 */
export function failureReason(kind: RequestFailureKind, t: TFn): string {
  switch (kind) {
    // 不写「连不上云端」:`core/repository.py` 的 `_remote_only` 在云端真连不上、和云端
    // 自己回 ≥500 这两种情况下都抛同一个 `RemoteServiceUnavailableError`,两者到前端都是
    // 503(`endpoints/reports.py` 的 `_dispatch_remote_only`),分不出到底是哪一种。
    case 'offline': return t('review:failure_offline', '云端暂时不可用');
    case 'not_found': return t('review:failure_not_found', '已经不在了');
    case 'no_credits': return t('review:failure_no_credits', '积分不足');
    case 'bad_sgf': return t('review:failure_bad_sgf', '这份谱读不出来');
    default: return '';
  }
}

/** 「做什么没成 · 为什么」。原因分不出时只说前半句。 */
export function failureLine(prefix: string, kind: RequestFailureKind, t: TFn): string {
  const reason = failureReason(kind, t);
  return reason ? `${prefix} · ${reason}` : prefix;
}
