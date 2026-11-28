import { expect, test, type Locator } from '@playwright/test';
import { freezeClock, KIOSK_VIEWPORT, stubBackendStatics } from './helpers/fourup';

test.use({ viewport: KIOSK_VIEWPORT });
test.describe.configure({ mode: 'serial' });   // 合成要读刚写出的 PNG,而 config 是 fullyParallel

/**
 * 屏 16 棋谱详情(L2 布局 A)。
 *
 * 造的谱**逐手照着稿子那张图**的前七手:
 *   1 Q16 D16 / 2 D4 Q4 / 3 Q10 R14 / 4 C14 F17 / 5 R7 Q7 / 6 E17 D10 / 7 C7
 * 走到第 13 手(= C7),和稿子上「第 13 / 241 手」对上。
 * SGF 坐标按列、行转成小写字母，row=0 在顶部。
 *
 * ⚠️ 三处预期差异:
 *  ① 稿子题头右上那枚 `界面未接` 蓝标 —— 说给读稿人听的,而且接上了就不成立。
 *  ② 稿子第三个动作键「送去复盘」**没有**:`POST /api/v1/reports/` 收 `user_game_id`,
 *    服务端拿它去 `UserGame` 表里查这一局是不是你下的,名局棋谱没有这一行;
 *    galaxy 的棋谱库也只有「在研究中打开」一个出口。画一个按下去必然报错的键更坏。
 *  ③ 题头补了段位(`black_rank` / `white_rank` 是库里真有的列)。
 *  另外这一屏总手数写的是**这份 fixture 真有的手数**,不是稿子那个 241 ——
 *  造一份 241 手的假谱只为了让角标好看,那就是拿假数据充门面。
 */
const COORDS: [string, number, number][] = [
  ['Q16', 3, 15], ['D16', 3, 3],
  ['D4', 15, 3], ['Q4', 15, 15],
  ['Q10', 9, 15], ['R14', 5, 16],
  ['C14', 5, 2], ['F17', 2, 5],
  ['R7', 12, 16], ['Q7', 12, 15],
  ['E17', 2, 4], ['D10', 9, 3],
  ['C7', 12, 2],
];

const LETTERS = 'abcdefghijklmnopqrs';
const MOVES = COORDS.map(([, row, col], i) => `;${i % 2 === 0 ? 'B' : 'W'}[${LETTERS[col]}${LETTERS[row]}]`).join('');

const ALBUM = {
  id: 7,
  player_black: '申真谞', player_white: '柯洁',
  black_rank: '九段', white_rank: '九段',
  event: '第 29 届三星杯', round_name: '半决赛',
  result: 'B+R', move_count: COORDS.length,
  date_played: '2026-06-30', board_size: 19, handicap: 0,
  komi: 7.5, rules: 'chinese', place: null, source: null,
  sgf_content: `(;FF[4]GM[1]SZ[19]${MOVES})`,
};

test.beforeEach(async ({ page }) => {
  await freezeClock(page);
  await page.addInitScript(() => {
    localStorage.setItem('token', 'fourup');
    localStorage.setItem('katrain_language', 'cn');
  });
  // 后端没起时 logo 会 502,取出来的图左上角是碎图标 —— 钉在仓里那份真字节上。
  await stubBackendStatics(page);
  await page.route('**/assets/textures/kaya-veneer-2k.jpg', route => route.fulfill({
    path: 'public/assets/textures/kaya-veneer-2k.jpg',
  }));
  await page.route('**/api/v1/auth/me', (route) => route.fulfill({
    json: { id: 1, username: '访客', rank: '5段', credits: 0 },
  }));
  await page.route('**/api/v1/kifu/albums/*', (route) => route.fulfill({ json: ALBUM }));
  await page.goto('/kiosk/kifu/7/replay');
  await page.waitForSelector('[data-testid="kifu-detail-actions"] button');
});

test('四图:棋谱详情 ←→ sample-go/shots/16-kifu-detail.png', async ({ page }) => {
  // 稿子停在第 13 手(C7),这里走到最后一手 —— 正好也是第 13 手。
  await page.getByRole('button', { name: '上一手', exact: true }).click();
  await page.getByRole('button', { name: '跳到最后', exact: true }).click();
  await page.waitForSelector('.kifu-replay-move-grid button[aria-pressed="true"]');
  await page.waitForLoadState('networkidle');

  await page.screenshot({ path: '/tmp/kiosk-16-replay.png', animations: 'disabled' });
});

async function rangeAccentBounds(slider: Locator, yOffset: number) {
  // Keep the keyboard focus outline out of the track and thumb measurements.
  await slider.blur();
  const png = await slider.screenshot();
  return slider.evaluate(async (input, { image, yOffset }) => {
    const bitmap = new Image();
    bitmap.src = `data:image/png;base64,${image}`;
    await bitmap.decode();
    const canvas = document.createElement('canvas');
    canvas.width = bitmap.width;
    canvas.height = bitmap.height;
    const context = canvas.getContext('2d')!;
    context.drawImage(bitmap, 0, 0);
    const pixels = context.getImageData(0, Math.floor(canvas.height / 2) + yOffset, canvas.width, 1).data;
    context.fillStyle = getComputedStyle(input).getPropertyValue('--accent');
    context.fillRect(0, 0, 1, 1);
    const accent = context.getImageData(0, 0, 1, 1).data;
    const matches = Array.from({ length: canvas.width }, (_, x) => x).filter(x =>
      [0, 1, 2].every(channel => pixels[4 * x + channel] === accent[channel]));
    return { first: matches[0], last: matches.at(-1) };
  }, { image: png.toString('base64'), yOffset });
}

async function thumbCenter(slider: Locator) {
  // Above the track, only the thumb paints the accent color.
  const { first, last } = await rangeAccentBounds(slider, -5);
  return (first! + last!) / 2;
}

test('the kiosk SGF replay thumb reaches both painted track ends', async ({ page }) => {
  const nav = page.getByTestId('kifu-detail-movenav');
  const slider = nav.getByRole('slider');
  const total = COORDS.length;
  await expect(slider).toHaveValue(String(total));
  const buttonBounds = await nav.getByRole('button').evaluateAll(buttons =>
    buttons.map(button => button.getBoundingClientRect().toJSON()));
  const last = await thumbCenter(slider);

  await nav.getByRole('button', { name: '回到开局', exact: true }).click();
  await expect(slider).toHaveValue('0');
  await expect(page.getByTestId('kifu-detail-moves')).toContainText(`第 0 / ${total} 手`);
  const first = await thumbCenter(slider);
  await slider.press('ArrowRight');
  await expect(slider).toHaveValue('1');
  const firstMove = await thumbCenter(slider);

  const middle = Math.floor(total / 2);
  for (let move = 1; move < middle; move++) await slider.press('ArrowRight');
  await expect(slider).toHaveValue(String(middle));
  const track = await rangeAccentBounds(slider, 0);
  const travel = track.last! - track.first!;
  expect(Math.abs(first - track.first!)).toBeLessThanOrEqual(1);
  expect(Math.abs(last - track.last!)).toBeLessThanOrEqual(1);
  expect(Math.abs(firstMove - (first + travel / total))).toBeLessThanOrEqual(1);

  const bounds = (await slider.boundingBox())!;
  expect(bounds.height).toBeGreaterThanOrEqual(44);
  expect(bounds.y + bounds.height).toBeLessThanOrEqual(KIOSK_VIEWPORT.height);
  const y = bounds.y + bounds.height / 2;
  await page.mouse.click(bounds.x + track.last! + 0.5, y);
  await expect(slider).toHaveValue(String(total));
  await expect(page.getByTestId('kifu-detail-moves')).toContainText(`第 ${total} / ${total} 手`);
  await page.mouse.click(bounds.x + track.first! + 0.5, y);
  await expect(slider).toHaveValue('0');
  expect(await nav.getByRole('button').evaluateAll(buttons =>
    buttons.map(button => button.getBoundingClientRect().toJSON()))).toEqual(buttonBounds);
});
