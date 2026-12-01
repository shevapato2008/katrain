import { describe, expect, it } from 'vitest';

import type { UserGameSummary } from '../../../api/userGamesApi';
import {
  failureLine, failureReason, historyCardTitle, isPlaySource, outcomeLine, rowDisc, rowState, rowTitle, yourColor,
} from './reviewPresentation';

/**
 * 这些判断错了**屏上看不出来** —— 出来的还是一句通顺的中文,只是说的是另一局棋。
 * 所以每一条都在这儿钉住。
 */

const t = (_key: string, fallback?: string) => fallback ?? '';

const game = (over: Partial<UserGameSummary> = {}): UserGameSummary => ({
  id: 'g', user_id: 1, title: null, player_black: '阿福', player_white: 'KataGo',
  black_rank: null, white_rank: '6 级', result: 'B+R', board_size: 19, rules: 'chinese',
  komi: 7.5, move_count: 187, source: 'play_ai', category: 'game', game_type: 'free',
  event: null, round_name: null, game_date: null, created_at: null, updated_at: null,
  ...over,
});

describe('yourColor —— 哪一方是「你」', () => {
  it('人机局按存谱时写进去的用户名认', () => {
    expect(yourColor(game(), '阿福')).toBe('B');
    expect(yourColor(game({ player_black: 'KataGo', player_white: '阿福' }), '阿福')).toBe('W');
  });

  // 这两类局在盒子上真会出现,而它们**没有「你」**。挑一方冒充你 ⇒
  // 「你(黑)中盘负」会写在一局你根本没下过的棋上。
  it('本地两人对局和导进来的谱都没有「你」', () => {
    expect(yourColor(game({ source: 'play_local', player_black: '小明', player_white: '小红' }), '阿福')).toBeNull();
    expect(yourColor(game({ source: 'import' }), '阿福')).toBeNull();
    expect(yourColor(game({ source: 'kifu_library' }), '阿福')).toBeNull();
  });

  it('名字对不上、或者压根没登录名时也不猜', () => {
    expect(yourColor(game(), '别人')).toBeNull();
    expect(yourColor(game({ user_color: 'B' }), '别人')).toBeNull();
    expect(yourColor(game(), null)).toBeNull();
    expect(yourColor(game({ user_color: 'B' }), null)).toBeNull();
  });

  it('带 user_color 时以权威执色为准，不依赖显示名与内部账号字符串相等，并支持占位名', () => {
    expect(yourColor(game({
      source: 'play_ai',
      platform: 'golaxy',
      player_black: '[golaxy] 星皮猴',
      player_white: 'u_f26119dcf289dbfd5617',
      display_player_white: 'shuang',
      user_color: 'W',
    }), 'shuang')).toBe('W');
    expect(yourColor(game({
      source: 'play_human',
      platform: 'ogs',
      game_type: 'pvp_online',
      player_black: 'u_f26119dcf289dbfd5617',
      display_player_black: 'shuang',
      player_white: 'OGS_Rival',
      user_color: 'B',
    }), 'u_f26119dcf289dbfd5617')).toBe('B');
    expect(yourColor(game({
      source: 'play_ai',
      game_type: 'ai_ladder_ranked',
      player_black: 'User',
      player_white: 'KataGo',
      display_player_black: 'shuang',
      user_color: 'B',
    }), 'u_f26119dcf289dbfd5617')).toBe('B');
    expect(yourColor(game({
      source: 'play_ai',
      player_black: 'You',
      player_white: 'KataGo',
      user_color: 'B',
    }), 'u_f26119dcf289dbfd5617')).toBe('B');
    expect(yourColor(game({
      source: 'play_ai',
      platform: 'golaxy',
      player_black: 'golaxy_bound_nick',
      player_white: '[golaxy] 星皮猴',
      display_player_black: 'golaxy_bound_nick',
      user_color: 'B',
    }), 'u_f26119dcf289dbfd5617')).toBeNull();
    expect(yourColor(game({ source: 'play_local', user_color: 'B' }), 'shuang')).toBeNull();
    expect(yourColor(game({ source: 'import', user_color: 'W' }), 'shuang')).toBeNull();
    expect(yourColor(game({ source: 'kifu_library', user_color: 'B' }), 'shuang')).toBeNull();
  });

  it('行首那颗子:没有「你」的用黑白各半', () => {
    expect(rowDisc('B')).toBe('b');
    expect(rowDisc('W')).toBe('w');
    expect(rowDisc(null)).toBe('rnd');
  });
});

describe('rowTitle —— 这一行是什么局', () => {
  it('自由人机写成 vs 对手 · 段位', () => {
    expect(rowTitle(game(), 'B', t)).toBe('vs KataGo · 6 级');
  });

  // 计分局必须认得出来 —— 它和自由对弈进的是同一条复盘线、同一份报告,
  // 区别只在这一局算不算分(国象 2026-07-28 拍板)。长成一个样就找不着了。
  it('计分局认得出来,不和自由对弈长成一个样', () => {
    expect(rowTitle(game({ game_type: 'ai_ladder_ranked' }), 'B', t)).toBe('升降级对弈 · KataGo · 6 级');
  });

  it('本地两人、导入谱、棋谱库各说各的', () => {
    expect(rowTitle(game({ source: 'play_local' }), null, t)).toBe('本地对局 · 两人');
    expect(rowTitle(game({ source: 'import', title: 'game-0731' }), null, t)).toBe('导入的棋谱 · game-0731');
    expect(rowTitle(game({ source: 'kifu_library', event: '第 29 届三星杯' }), null, t)).toBe('第 29 届三星杯');
  });

  it('判不出「你」的人机局把两个名字并排,不挑一方当对手', () => {
    expect(rowTitle(game(), null, t)).toBe('vs 阿福 — KataGo');
  });

  // P15:屏 04 承诺「名字留空就不编名字」⇒ 两个名字都空的本地局照稿子写「未记名」。
  it('本地对局两个名字都空写「未记名」,有一个名字就是「两人」', () => {
    expect(rowTitle(game({ source: 'play_local', player_black: '', player_white: '' }), null, t)).toBe('本地对局 · 未记名');
    expect(rowTitle(game({ source: 'play_local', player_black: null, player_white: '  ' }), null, t)).toBe('本地对局 · 未记名');
    expect(rowTitle(game({ source: 'play_local', player_black: '小明', player_white: '' }), null, t)).toBe('本地对局 · 两人');
  });

  it('研究存档有自己的标题,不落成「人机对弈」', () => {
    expect(rowTitle(game({ source: 'research', title: '柯洁 vs 申真谞' }), null, t)).toBe('研究存档 · 柯洁 vs 申真谞');
    expect(rowTitle(game({ source: 'research', title: null, player_black: null, player_white: null }), null, t))
      .toBe('研究存档');
  });

  it('跨平台局（Golaxy / OGS / Fox）和未带 platform 的在线对弈展示对应标签且不漏内部句柄', () => {
    const golaxy = game({
      source: 'play_ai',
      platform: 'golaxy',
      player_black: '[golaxy] 星皮猴',
      player_white: 'u_f26119dcf289dbfd5617',
      display_player_black: '[golaxy] 星皮猴',
      display_player_white: '',
      user_color: 'W',
      result: 'W+R',
    });
    const ogs = game({
      source: 'play_human',
      platform: 'ogs',
      game_type: 'pvp_online',
      player_black: 'u_f26119dcf289dbfd5617',
      display_player_black: 'shuang',
      player_white: 'OGS_Rival',
      display_player_white: 'OGS_Rival',
      user_color: 'B',
      result: 'B+R',
    });
    const fox = game({
      source: 'play_ai',
      platform: 'fox',
      player_black: 'u_f26119dcf289dbfd5617',
      display_player_black: 'shuang',
      player_white: '[fox] 绝艺',
      display_player_white: '[fox] 绝艺',
      user_color: 'B',
      result: 'W+R',
    });
    const unplatformedPvp = game({
      source: 'play_human',
      platform: null,
      game_type: 'pvp_online',
      player_black: 'u_f26119dcf289dbfd5617',
      display_player_black: '',
      player_white: 'Rival',
      display_player_white: 'Rival',
      white_rank: null,
      user_color: 'B',
      result: 'B+R',
    });

    expect(rowTitle(golaxy, 'W', t)).toBe('Cross-platform · Golaxy');
    expect(historyCardTitle(golaxy, 'W', t)).toBe('Cross-platform · Golaxy');
    expect(outcomeLine(golaxy, 'W', t)).toBe('你(白)中盘胜');

    expect(rowTitle(ogs, 'B', t)).toBe('Cross-platform · OGS');
    expect(historyCardTitle(ogs, 'B', t)).toBe('Cross-platform · OGS');
    expect(outcomeLine(ogs, 'B', t)).toBe('你(黑)中盘胜');

    expect(rowTitle(fox, 'B', t)).toBe('Cross-platform · Fox');
    expect(historyCardTitle(fox, 'B', t)).toBe('Cross-platform · Fox');
    expect(outcomeLine(fox, 'B', t)).toBe('你(黑)中盘负');

    expect(rowTitle(unplatformedPvp, 'B', t)).toBe('人人对弈 · Rival');
    expect(historyCardTitle(unplatformedPvp, 'B', t)).toBe('人人对弈');
    expect(outcomeLine(unplatformedPvp, 'B', t)).toBe('你(黑)中盘胜');
  });
});

describe('outcomeLine —— 这一局怎么结束的', () => {
  it('中盘胜负带上「你(黑)」', () => {
    expect(outcomeLine(game({ result: 'B+R' }), 'B', t)).toBe('你(黑)中盘胜');
    expect(outcomeLine(game({ result: 'B+R' }), 'W', t)).toBe('你(白)中盘负');
  });

  // 单位跟着规则走,而且**缺省值必须是能上屏的字** —— `t(key, '')` 在翻译表没加载时
  // 会退回 key 本身,四图里真的出现过「负 6.5result:points_zi」。
  it('数目的局把目数和单位放在胜负后面', () => {
    expect(outcomeLine(game({ result: 'W+6.5' }), 'B', t)).toBe('你(黑)负 6.5 子');
    expect(outcomeLine(game({ result: 'W+2.5', rules: 'japanese' }), 'W', t)).toBe('你(白)胜 2.5 目');
    // 规则认不出来时不留一个悬空的空格
    expect(outcomeLine(game({ result: 'W+2.5', rules: 'aga' }), 'W', t)).toBe('你(白)胜 2.5');
  });

  it('超时和弃权各有各的说法', () => {
    expect(outcomeLine(game({ result: 'W+T' }), 'B', t)).toBe('你(黑)超时负');
    expect(outcomeLine(game({ result: 'B+F' }), 'B', t)).toBe('你(黑)弃权胜');
  });

  it('没有「你」的局按赢家念', () => {
    expect(outcomeLine(game({ result: 'B+R' }), null, t)).toBe('黑中盘胜');
    expect(outcomeLine(game({ result: 'W+2.5' }), null, t)).toBe('白胜 2.5 子');
  });

  // 没有 result **就是没下完**,不是和棋、也不是「不知道」。
  it('没有结果的局说的是「下到第几手就退出了」', () => {
    expect(outcomeLine(game({ result: null, move_count: 22 }), 'B', t)).toBe('下到第 22 手就退出了');
  });

  // P14:导入的谱没写 RE 不等于「中途退出」—— 那一句只属于对弈局。
  it('导入的谱、棋谱库、研究存档没有结果时说「谱里没写结果」,不说「就退出了」', () => {
    for (const source of ['import', 'kifu_library', 'research']) {
      expect(outcomeLine(game({ source, result: null, move_count: 187 }), null, t)).toBe('谱里没写结果');
    }
  });

  // `Void` 是 SGF 规范里定义好的「不判胜负」,今天由星阵人机局写进来(AI 停手或认输,分不出是哪种)。
  // 照它的意思念,不是猜;规范之外的写法仍原样念。
  it('Void 念成「这盘没有判出胜负」', () => {
    expect(outcomeLine(game({ result: 'Void' }), 'B', t)).toBe('这盘没有判出胜负');
    expect(outcomeLine(game({ result: 'void' }), null, t)).toBe('这盘没有判出胜负');
  });

  it('后端存了别的写法就原样念,不猜', () => {
    expect(outcomeLine(game({ result: 'Unknown' }), 'B', t)).toBe('Unknown');
  });
});

describe('rowState —— 分析到哪一步了', () => {
  const task = (over: Record<string, unknown> = {}) => ({
    id: 7, user_game_id: 'g', status: 'completed', report_type: 'normal' as const,
    total_moves: 187, analyzed_moves: 187, requested_visits: 500, ...over,
  });

  // ⚠️ **报告是按档发的** —— 同一局可以同时挂标准和精读两份。`taskId` 取最细的那一份,
  // 但 `taskIds` 必须把两档都带出来:一个「查看报告」键指不了两个 id。
  it('两档都跑完时把两个 id 都带出来,taskId 取更细的那一份', () => {
    expect(rowState(game(), { completedNormal: task(), completedDeep: task({ id: 9, report_type: 'deep' }) }))
      .toEqual({
        kind: 'analyzed',
        taskId: 9,
        taskIds: [{ tier: 'normal', id: 7 }, { tier: 'deep', id: 9 }],
      });
  });

  it('只有一档时 taskIds 也只有一条 —— 行尾据此决定画一个键还是两个', () => {
    expect(rowState(game(), { completedNormal: task() }))
      .toEqual({ kind: 'analyzed', taskId: 7, taskIds: [{ tier: 'normal', id: 7 }] });
  });

  it('ordinary completed does not hide advanced active progress', () => {
    expect(rowState(game(), { completedNormal: task(), activeDeep: task({ id: 8, report_type: 'deep', status: 'running', analyzed_moves: 31 }) }))
      .toMatchObject({ kind: 'running', taskId: 8, analyzed: 31 });
  });

  it('正在跑的带上进度', () => {
    expect(rowState(game(), { activeNormal: task({ status: 'running', analyzed_moves: 31 }) }))
      .toEqual({ kind: 'running', taskId: 7, analyzed: 31, total: 187 });
  });

  // Failed tasks retain the measured frontier; retry authorization belongs to the billing flow.
  it('跑了一半断掉的自己一档,不和「一手都没算成」混在一起', () => {
    expect(rowState(game(), { failedNormal: task({ status: 'failed', analyzed_moves: 96 }) }))
      .toEqual({ kind: 'partial', taskId: 7, analyzed: 96, total: 187 });
    expect(rowState(game(), { failedNormal: task({ status: 'failed', analyzed_moves: 0 }) }))
      .toEqual({ kind: 'failed', taskId: 7 });
  });

  it('任务的总手数是 0 时退回这局自己的手数 —— 不写「31/0」', () => {
    expect(rowState(game({ move_count: 240 }), { activeNormal: task({ status: 'pending', total_moves: 0, analyzed_moves: 0 }) }))
      .toEqual({ kind: 'running', taskId: 7, analyzed: 0, total: 240 });
  });

  it('没有任务时,下完的叫「未分析」、没下完的叫「未终局」', () => {
    expect(rowState(game(), {})).toEqual({ kind: 'unanalyzed' });
    expect(rowState(game({ result: null }), {})).toEqual({ kind: 'unfinished' });
  });

  // P14:「未终局」挡的是「半局报告 + 离线算完再回去接着下」,那只对对弈局成立。
  it('「未终局」只给对弈局;没写结果的导入谱、棋谱库、研究存档算「未分析」', () => {
    for (const source of ['play_ai', 'play_local', 'play_human']) {
      expect(rowState(game({ source, result: null }), {})).toEqual({ kind: 'unfinished' });
    }
    for (const source of ['import', 'kifu_library', 'research']) {
      expect(rowState(game({ source, result: null }), {})).toEqual({ kind: 'unanalyzed' });
    }
  });
});

describe('isPlaySource —— 这一局是不是下出来的', () => {
  it('人机、本地两人、在线人人算;导入、棋谱库、研究存档和空值都不算', () => {
    expect(['play_ai', 'play_local', 'play_human'].map((s) => isPlaySource(s))).toEqual([true, true, true]);
    expect(['import', 'kifu_library', 'research', '', null, undefined].map((s) => isPlaySource(s)))
      .toEqual([false, false, false, false, false, false]);
  });
});

describe('failureLine —— 请求失败时屏上怎么说', () => {
  // 分不出原因时**不编一个**:「稍后再试」对一个永久的 409 是假话。也不印后端原文。
  it('分得出原因就说「做什么没成 · 为什么」,分不出只说前半句', () => {
    expect(failureLine('删除对局失败', 'offline', t)).toBe('删除对局失败 · 云端暂时不可用');
    expect(failureLine('报告读不出来', 'not_found', t)).toBe('报告读不出来 · 已经不在了');
    expect(failureLine('生成报告', 'no_credits', t)).toBe('生成报告 · 积分不足');
    expect(failureLine('导入 SGF 失败', 'bad_sgf', t)).toBe('导入 SGF 失败 · 这份谱读不出来');
    expect(failureLine('删除对局失败', 'other', t)).toBe('删除对局失败');
    expect(failureReason('other', t)).toBe('');
  });
});
