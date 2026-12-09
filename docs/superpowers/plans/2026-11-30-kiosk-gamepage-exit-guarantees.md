# Kiosk GamePage Unconditional Exit Guarantees Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate every modal trap, z-index/backdrop occlusion, disabled-button deadlock, infinite network stall, and misclassified resign response across all Kiosk game modes (`pvp_local`, `free`, `ai_ladder_ranked`, `golaxy`, `pvp_online`/OGS/Fox, `pvp_lobby`) so a player can always exit `GamePage` cleanly within 1–2 taps.

**Architecture:** `.kiosk-game-side-dialog` (`katrain/web/ui/src/kiosk-shell/go-screens.css:2643-2658`) makes `.MuiBackdrop-root` transparent and draws its scrim over the right half of the viewport (`left: 50%+28px`, `top: 56px`), leaving the board and the pagebar `退出对局` button (`y=77`) visually exposed while MUI's full-viewport `.MuiDialog-container` (`1024×600`, `zIndex: 1300`) sets `aria-hidden="true"` on `#root` and intercepts all taps. Therefore:
1. **Strict Modal Priority Arbitration**: `sessionGone` > `showExitConfirm` > `showResignConfirm` > all recovery/action modals (`VisionSyncOverlay`, `PhysicalSyncEscalationDialog`, `EngineMoveErrorDialog`, `opponentCountRequest`, `ConsumptionQuoteDialog`). Higher-priority modals MUST suppress lower-priority `open` props (keeping state mounted where needed, e.g. `EngineMoveErrorDialog` dismissed-token bookkeeping).
2. **Every Blocking Surface Exposes an Escape**: Every modal over `GamePage` MUST have either a direct unconditional `退出对局` (`onExit` → `showExitConfirm`) OR an always-enabled synchronous close button plus `onClose`.
3. **Exit Never Waits on Network or WebSocket**: `退出对局` (`LocalConfirmGame` & `GamePage` header), `先离开，不认输`, and `退出不保存` MUST NEVER be disabled by `busy` / `recognizing` / `sending` / WS disconnect; HTTP mutations in confirm/resign/count/billing/delete paths MUST have bounded timeouts.
4. **Game-Over State Arbitration & Truthful Copy**: Entering `isGameOver` closes in-game resign/quote dialogs and suppresses the `connectionLost === 'dropped'` Snackbar while `EndgameCard` (which also gains `onClose`) is shown; `game:connection_dropped` locale copy must match neutral wording across `.po`/`.mo`; OGS `POST /api/resign` (`status: "pending"`) must not be misclassified as `session_gone`.

**Tech Stack:** React 18, TypeScript, MUI Dialog/Snackbar, Vitest, Vite (`build:kiosk-2d` & `build`), Python gettext compiler (`scripts/compile_gettext_catalogs.py` via `polib`).

**Coordination Note:** Coordinates cleanly with `docs/superpowers/plans/2026-11-30-rk3562-physical-move-safety.md` Task 6 (`MoveConflictDialog`, `AmbiguousMoveCard`, `visionRecovery.ts`). Tasks E1–E4 below can be executed right after or integrated directly alongside Task 6 before Task 7 acceptance testing and final whole-branch `Model="pro"` code review.

**Global Invariants & Dual-Build Gate:**
- Both `npm run build:kiosk-2d` (SmartBox Kiosk 2D shell) AND `npm run build` (shared web UI, since `useGameSession.ts` and `api.ts` are shared) + `npx tsc --noEmit` MUST pass cleanly.
- Every `<Dialog>` opened above `GamePage` MUST stay yielded when `showExitConfirm || sessionGone` is true.
- `先离开，不认输` and `退出不保存` MUST remain synchronously clickable at all times.

---

## Complete GamePage Modal & Overlay Audit Inventory (18 Surfaces Scanned)

| # | Surface | Location | Trigger (`open`) | Yields to `showExitConfirm`? | Has `onExit`? | Has `onClose` / reliable dismiss? | Risk / Action |
|---|---|---|---|---|---|---|---|
| 1 | `CaptureGuide` | `VisionSyncOverlay.tsx:390-392`, `CaptureGuide.tsx:44-118` | `blocking.kind === 'capture'` | Yes | **NO** | **NO** (`onDismiss` omitted → dead 30s skip) | **P0 → Task E1** |
| 2 | `EngineMoveErrorDialog` | `GamePage.tsx:2078-2086`, `EngineMoveErrorDialog.tsx:140-193` | `physicalPlay && !isGameOver && physicalEngineError` | **NO** | **NO** (only `认输` → `showResignConfirm`) | **NO** (`waiting` phase only has `认输`) | **P0 → Task E2** |
| 3 | `opponentCountRequest` | `GamePage.tsx:1849-1859` | `lobbyGame && !!opponentCountRequest` | **NO** | **NO** | **NO** (`respondCount` needs network) | **P0 → Task E2** |
| 4 | `LocalConfirmGame` header buttons | `LocalConfirmGame.tsx:128,170`, `GamePage.tsx:576` | `pvp_local` layout | N/A | **Disabled when `busy`** | `busy = sending \|\| recognizing` freezes on WS drop/stalled HTTP | **P0 → Task E3** |
| 5 | `AmbiguousMoveCard` | `VisionSyncOverlay.tsx:412-423`, `AmbiguousMoveCard.tsx:24-75` | `blocking.kind === 'stone'` | Yes | Planned Task 6 | Local reject only | **P1 → Task 6 / E1** |
| 6 | `MoveConflictDialog` | Planned Task 6 | `blocking.kind === 'conflict'` | Planned Yes | Planned Yes | Planned Resample + Exit | **Tracked in Task 6** |
| 7 | `EndgameCard` + `connectionLost` Snackbar | `GamePage.tsx:160,1600-1612`, `katrain.po:4305` | `isGameOver && !timeoutLoserColor` + `dropped` | N/A (`isGameOver`) | `确认终局` / `留在棋盘` | **No `onClose`; post-game `dropped` toast points at occluded `退出对局`** | **P1 → Task E3** |
| 8 | `showResignConfirm` | `GamePage.tsx:1862-1906` | `showResignConfirm` | N/A | **NO fallback / no inline `resignError`** | Not cleared on `isGameOver` | **P1/P2 → Task E2** |
| 9 | OGS `resign` response | `useGameSession.ts:468`, `server.py:2920` | OGS `POST /api/resign` returns `{status: 'pending'}` | N/A | N/A | Falsely sets `connectionLost='gone'` | **P1 → Task E4** |
| 10 | `PhysicalSyncEscalationDialog` | `GamePage.tsx:2064-2070`, `PhysicalSyncEscalationDialog.tsx:17-49` | `physicalPlay && !isGameOver && escalationOpen` | **NO** | **NO** | `继续等待` / `改用屏幕落子`, no `onClose` | **P1 → Task E1** |
| 11 | `VisionSyncOverlay` `board_lost` | `VisionSyncOverlay.tsx:428-450` | `boardLostOpen && !suppressBoardLost && blocking === null` | Yes | **NO** | `确定` dismisses | **P2 → Task E1** |
| 12 | `sessionGone` | `GamePage.tsx:1958-1973` | `sessionGone && !gameGoneAcknowledged` | N/A | Yes (`回到对局`) | Mounted before #1/#2/#10 without suppressing them | **P1 → Task E1/E2** |
| 13 | `ConsumptionQuoteDialog` | `GamePage.tsx:2040`, `ConsumptionQuoteDialog.tsx:22-28` | `!!paid.pendingQuote` | **NO** | **NO** | `取消` disabled on `busy`; no fetch timeout; ignores `isGameOver` | **P1 → Task E4** |
| 14 | `BoardMismatchDialog` | `BoardMismatchDialog.tsx:33-89` | `blocking.kind === 'mismatch'` | Yes | **YES (`b863a2c37`)** | Yes | **OK** |
| 15 | `showExitConfirm` | `GamePage.tsx:1909-1954` | `showExitConfirm` | N/A | Yes (`先离开，不认输` / `退出不保存`) | `认输并退出` lacks in-flight busy guard; no timeout | **P2 → Task E4** |
| 16 | `RecalibrationModal` | `GamePage.tsx:1635`, `RecalibrationModal.tsx:29-111` | `recalOpen && !escalationOpen && !showExitConfirm` | Yes | Yes | Always-enabled `仍要继续` / `退出对局` | **OK** |
| 17 | `TerritoryDialog` | `GamePage.tsx:1785-1801`, `TerritoryDialog.tsx:26-60` | `rankedTerritory` / `engineTerritory` | No | No | Always-enabled synchronous `关闭领地，继续下棋` + `onClose` | **OK** |
| 18 | `GeometryCalibrationScreen` lighting scrim & minor info dialogs | `GeometryCalibrationScreen.tsx:720-738` | `lightingIssue` | N/A | **`取消标定` fails without fallback to `onBack`** | Minor dialogs verified synchronous close | **P2 → Task E4** |

---

### Task E1: Modal Priority Arbitration & Exit Escapes Across Vision / Physical Recovery Dialogs (P0-1, P1-3, P1-5, P2-1)

**Files:**
- Modify: `katrain/web/ui/src/kiosk/components/vision/CaptureGuide.tsx:16-118`
- Modify: `katrain/web/ui/src/kiosk/components/physical/AmbiguousMoveCard.tsx:1-77` (coordinate with Task 6)
- Modify: `katrain/web/ui/src/kiosk/components/physical/PhysicalSyncEscalationDialog.tsx:5-49`
- Modify: `katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.tsx:389-451`
- Modify: `katrain/web/ui/src/kiosk/pages/GamePage.tsx:2021-2023,2064-2070`
- Test: `katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.test.tsx`, `katrain/web/ui/src/kiosk/pages/GamePage.test.tsx`

- [ ] **Step 1: Write failing tests**
  1. In `VisionSyncOverlay.test.tsx`:
     - Emitting `capture_pending` renders `CaptureGuide` with a clickable `退出对局` button from t=0; clicking it invokes `onExit`.
     - Rendering `VisionSyncOverlay` with `exitConfirmationOpen={true}` hides `CaptureGuide` and `board_lost` dialogs.
     - `board_lost` dialog renders `退出对局` when `onExit` is provided and invokes `onExit`.
  2. In `GamePage.test.tsx`:
     - When `CaptureGuide` is active (`capture_pending`), clicking `退出对局` sets `showExitConfirm = true` (hiding `CaptureGuide`), clicking `取消` restores `CaptureGuide`, and clicking `先离开，不认输` navigates away cleanly.
     - When `PhysicalSyncEscalationDialog` is open, clicking `退出对局` hides it behind `showExitConfirm`; triggering `sessionGone` while `CaptureGuide` or `PhysicalSyncEscalationDialog` is active hides those dialogs so `回到对局` on `sessionGone` is directly clickable.

- [ ] **Step 2: Run targeted tests to verify RED**
  ```bash
  cd katrain/web/ui && npx vitest run src/kiosk/components/vision/VisionSyncOverlay.test.tsx src/kiosk/pages/GamePage.test.tsx
  ```

- [ ] **Step 3: Implement modal arbitration & unconditional `onExit` buttons**
  1. In `katrain/web/ui/src/kiosk/components/vision/CaptureGuide.tsx`:
     - Add `onExit?: () => void;` to `CaptureGuideProps`.
     - Render header row (matching `BoardMismatchDialog.tsx:41-48`) in `<Dialog>` whenever `onExit` is provided:
       ```tsx
       {onExit && (
         <DialogActions sx={{ justifyContent: 'center', gap: 1, pb: 2 }}>
           <Button variant="outlined" color="inherit" size="large" onClick={onExit}>
             {t('Exit Game', '退出对局')}
           </Button>
           {showSkip && onDismiss && (
             <Button variant="outlined" color="warning" size="large" onClick={onDismiss}>
               {t('跳过', '跳过')}
             </Button>
           )}
         </DialogActions>
       )}
       ```
       (If `!onExit && showSkip && onDismiss`, preserve the single `跳过` action block cleanly.)
  2. In `katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.tsx`:
     - Pass `onExit={onExit}` and `onDismiss={() => setRecovery((s) => ({ ...s, blocking: null }))}` to `<CaptureGuide>` at line `391`.
     - Ensure `onExit={onExit}` is passed to `<AmbiguousMoveCard>` at line `413`.
     - In the `board_lost` `<Dialog>` (lines `428-450`), add `退出对局` alongside `确定` whenever `onExit` is passed (`<Button variant="outlined" color="inherit" onClick={onExit}>{t('Exit Game', '退出对局')}</Button>`).
  3. In `katrain/web/ui/src/kiosk/components/physical/PhysicalSyncEscalationDialog.tsx`:
     - Add `onExit?: () => void;` to `Props` and render `{onExit && <Button color="inherit" onClick={onExit}>{t('Exit Game', '退出对局')}</Button>}` in `<DialogActions>`.
  4. In `katrain/web/ui/src/kiosk/pages/GamePage.tsx`:
     - Line `2022`: set `exitConfirmationOpen={showExitConfirm || sessionGone}` on `<VisionSyncOverlay>`.
     - Lines `2065-2070`: set `open={physicalPlay && !isGameOver && escalationOpen && !showExitConfirm && !sessionGone}` and pass `onExit={handleExit}` on `<PhysicalSyncEscalationDialog>`.

- [ ] **Step 4: Run targeted tests to verify GREEN**
  ```bash
  cd katrain/web/ui && npx vitest run src/kiosk/components/vision/VisionSyncOverlay.test.tsx src/kiosk/pages/GamePage.test.tsx && npx tsc --noEmit
  ```

- [ ] **Step 5: Commit**
  ```bash
  git add katrain/web/ui/src/kiosk/components/vision/CaptureGuide.tsx katrain/web/ui/src/kiosk/components/physical/AmbiguousMoveCard.tsx katrain/web/ui/src/kiosk/components/physical/PhysicalSyncEscalationDialog.tsx katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.tsx katrain/web/ui/src/kiosk/pages/GamePage.tsx katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.test.tsx katrain/web/ui/src/kiosk/pages/GamePage.test.tsx
  git commit -m "fix(ui): enforce modal priority arbitration and exit escapes in vision recovery dialogs"
  ```

---

### Task E2: Eliminate Dead-End Exit Traps in `EngineMoveErrorDialog`, `opponentCountRequest`, and `showResignConfirm` (P0-2, P0-3, P2-4)

**Files:**
- Modify: `katrain/web/ui/src/kiosk/components/physical/EngineMoveErrorDialog.tsx:1-206`
- Modify: `katrain/web/ui/src/kiosk/pages/GamePage.tsx:322-329,1849-1906,2078-2086`
- Test: `katrain/web/ui/src/kiosk/pages/GamePage.test.tsx` (and `EngineMoveErrorDialog` component unit coverage)

- [ ] **Step 1: Write failing tests**
  1. Physical Golaxy `EngineMoveErrorDialog` (`phase === 'error'` AND `phase === 'waiting'`) when `API.resign` rejects:
     - Renders an enabled `退出对局` button even while `busy` or `waiting` for stone removal; clicking it opens `showExitConfirm` while hiding `EngineMoveErrorDialog` (`suppressed={true}`), preserving the error token if the user clicks `取消` in `showExitConfirm`, and exiting cleanly when the user clicks `先离开，不认输`.
  2. `pvp_lobby` `opponentCountRequest` dialog when `API.respondCount` rejects:
     - Exposes `退出对局`; clicking it hides `opponentCountRequest` and opens `showExitConfirm`, enabling `先离开，不认输` to leave back to `/kiosk/play/pvp/lobby`.
  3. `showResignConfirm`:
     - Displays `resignError` inline inside `<DialogContent>` and shows a `先离开，不认输` fallback when resign fails in non-local games.
     - Automatically clears `showResignConfirm` and `ogsNoDeadConfirm` when `sessionIsGameOver` becomes `true`.

- [ ] **Step 2: Run targeted tests to verify RED**
  ```bash
  cd katrain/web/ui && npx vitest run src/kiosk/pages/GamePage.test.tsx
  ```

- [ ] **Step 3: Implement dead-end fixes**
  1. In `katrain/web/ui/src/kiosk/components/physical/EngineMoveErrorDialog.tsx`:
     - Add `onExit?: () => void;` and `suppressed?: boolean;` to `Props`.
     - Render `<Dialog open={open && !suppressed} maxWidth="xs" fullWidth className="kiosk-game-side-dialog">` so local `phase` and `dismissedToken` stay preserved while `showExitConfirm`, `showResignConfirm`, or `sessionGone` is open.
     - In BOTH `phase === 'error'` (`DialogActions` around lines `161-171`) and `phase === 'waiting'` (`DialogActions` around lines `186-190`), render `{onExit && <Button onClick={onExit} color="inherit">{t('Exit Game', '退出对局')}</Button>}` unconditionally (NOT disabled by `busy`).
  2. In `katrain/web/ui/src/kiosk/pages/GamePage.tsx`:
     - Lines `2078-2086`: pass `onExit={handleExit}` and `suppressed={showExitConfirm || showResignConfirm || sessionGone}` to `<EngineMoveErrorDialog>`.
     - Lines `1849-1859` (`opponentCountRequest`): change `open={!!opponentCountRequest && !showExitConfirm && !sessionGone}` and add `{<Button color="inherit" onClick={handleExit}>{t('Exit Game', '退出对局')}</Button>}` in `<DialogActions>`.
     - Lines `1880-1905` (`showResignConfirm` non-local): render `{resignError && <DialogContent><Alert severity="error">{resignErrorText}</Alert></DialogContent>}` (matching `showExitConfirm`'s `resignError` banner helper), and add `先离开，不认输` (`onClick={() => { setShowResignConfirm(false); navigate(onlineGame ? onlineHome : '/kiosk/play'); }}`) whenever `resignError` is shown (or always cleanly alongside `取消` / `认输`). Clear `setResignError(null)` when opening/closing.
     - Lines `322-329` (`useEffect` on `sessionIsGameOver`): add `setShowResignConfirm(false);` and `setOgsNoDeadConfirm(null);`.

- [ ] **Step 4: Run targeted tests to verify GREEN**
  ```bash
  cd katrain/web/ui && npx vitest run src/kiosk/pages/GamePage.test.tsx && npx tsc --noEmit
  ```

- [ ] **Step 5: Commit**
  ```bash
  git add katrain/web/ui/src/kiosk/components/physical/EngineMoveErrorDialog.tsx katrain/web/ui/src/kiosk/pages/GamePage.tsx katrain/web/ui/src/kiosk/pages/GamePage.test.tsx
  git commit -m "fix(ui): remove dead-end exit traps in engine error, count request, and resign dialogs"
  ```

---

### Task E3: Unlock `LocalConfirmGame` Exit During `busy`/WS-Drop & Fix Post-`isGameOver` `connectionLost` + `EndgameCard` Trap (P0-4, P1-1)

**Files:**
- Modify: `katrain/web/ui/src/kiosk/components/game/LocalConfirmGame.tsx:124-130`
- Modify: `katrain/web/ui/src/kiosk/pages/GamePage.tsx:156-190,570-578,1600-1612`
- Modify: `katrain/i18n/locales/*/LC_MESSAGES/katrain.po` (`msgid "game:connection_dropped"` across active catalogs, e.g. `cn`, `tw`, `en`, `jp`, `ko`, etc.) + recompile `.mo` via `scripts/compile_gettext_catalogs.py`
- Test: `katrain/web/ui/src/kiosk/components/game/LocalConfirmGame.test.tsx`, `katrain/web/ui/src/kiosk/pages/GamePage.test.tsx`

- [ ] **Step 1: Write failing tests**
  1. In `LocalConfirmGame.test.tsx`:
     - Pass `busy={true}` (simulating `sending` or `recognizing`) and assert the `退出对局` header button (`t('game:exit_game', '退出对局')`) is **NOT disabled** (`expect(exitBtn).toBeEnabled()`) and clicking it triggers `onExit`.
  2. In `GamePage.test.tsx`:
     - In `pvp_local` mode with `local_confirmation.enabled = true`, `local_confirmation.status = 'recognizing'`, and `connectionLost = 'dropped'`: assert `退出对局` is clickable, opens `退出这局？`, and tapping `退出不保存` navigates to `/kiosk/play`.
     - Render `isGameOver = true` (`end_result = 'W+T'`) with `connectionLost = 'dropped'`: assert `game:connection_dropped` / `实时连接断了` toast is **not rendered**, and `EndgameCard` closes cleanly when `onClose` fires.

- [ ] **Step 2: Run targeted tests to verify RED**
  ```bash
  cd katrain/web/ui && npx vitest run src/kiosk/components/game/LocalConfirmGame.test.tsx src/kiosk/pages/GamePage.test.tsx
  ```

- [ ] **Step 3: Implement `LocalConfirmGame`, `EndgameCard`, `connectionLost` gate, and `.po`/`.mo` alignment**
  1. `katrain/web/ui/src/kiosk/components/game/LocalConfirmGame.tsx:128`: remove `disabled={busy}` from the `退出对局` button (`<button type="button" onClick={onExit}>...`).
  2. `katrain/web/ui/src/kiosk/pages/GamePage.tsx:576`: change `recognizing: confirmationGame?.local_confirmation?.status === 'recognizing'` to `recognizing: !session.connectionLost && confirmationGame?.local_confirmation?.status === 'recognizing'`.
  3. `katrain/web/ui/src/kiosk/pages/GamePage.tsx:160`: add `onClose={() => setDismissed(true)}` on `<Dialog open className="kiosk-game-side-dialog" data-testid="endgame-card" onClose={() => setDismissed(true)}>`.
  4. `katrain/web/ui/src/kiosk/pages/GamePage.tsx:1602`: change `open={!!session.connectionLost && !connectionNoticeDismissed}` to `open={!!session.connectionLost && !connectionNoticeDismissed && !(isGameOver && session.connectionLost === 'dropped')}`.
  5. Update `msgid "game:connection_dropped"` in `katrain/i18n/locales/cn/LC_MESSAGES/katrain.po` (lines `4305-4306`: `"实时连接断了，棋盘不会自动更新，可以点「退出对局」离开这一局"`) and the remaining locales (`tw`, `en`, `jp`, `ko`, etc.) so none instruct `「先离开，不认输」`, then run `uv run --no-sync python scripts/compile_gettext_catalogs.py`.

- [ ] **Step 4: Run targeted tests + i18n parity check to verify GREEN**
  ```bash
  uv run --no-sync python scripts/compile_gettext_catalogs.py
  cd katrain/web/ui && npx vitest run src/kiosk/components/game/LocalConfirmGame.test.tsx src/kiosk/pages/GamePage.test.tsx src/kiosk/components/aiLadder/KioskAiLadderOpponent.parity.test.tsx && npx tsc --noEmit
  ```

- [ ] **Step 5: Commit**
  ```bash
  git add katrain/web/ui/src/kiosk/components/game/LocalConfirmGame.tsx katrain/web/ui/src/kiosk/pages/GamePage.tsx katrain/web/ui/src/kiosk/components/game/LocalConfirmGame.test.tsx katrain/web/ui/src/kiosk/pages/GamePage.test.tsx katrain/i18n/locales/
  git commit -m "fix(ui,i18n): keep local-play exit enabled, dismiss EndgameCard cleanly, and suppress post-game drop toast"
  ```

---

### Task E4: Fix OGS `resign` `status: "pending"` Misclassification, Add Bounded Timeouts & Exit Hardening (P1-2, P1-4, P2-2, P2-3)

**Files:**
- Modify: `katrain/web/ui/src/api.ts:573-660` (bounded timeout helper for `apiPost` and exit/resign/delete/confirm/count mutations)
- Modify: `katrain/web/ui/src/hooks/useGameSession.ts:455-485`
- Modify: `katrain/web/ui/src/kiosk/pages/GamePage.tsx:322-329,991,1028,1922-1953,2040`
- Modify: `katrain/web/ui/src/kiosk/components/vision/GeometryCalibrationScreen.tsx:720-738`
- Test: `katrain/web/ui/src/hooks/useGameSession.test.ts`, `katrain/web/ui/src/kiosk/pages/GamePage.test.tsx`

- [ ] **Step 1: Write failing tests**
  1. In `katrain/web/ui/src/hooks/useGameSession.test.ts`:
     - `handleAction('resign')` when `API.resign` returns `{ session_id: 's1', state: minimalState(), status: 'pending' }` keeps `connectionLost === null` and applies `state` cleanly.
     - `handleAction('resign')` / `handleAction('timeout')` returning `{ status: 'session_gone' }` still sets `connectionLost = 'gone'`.
  2. In `katrain/web/ui/src/kiosk/pages/GamePage.test.tsx`:
     - Active `ConsumptionQuoteDialog` quote is cancelled automatically when `isGameOver` transitions to `true`.
     - In `showExitConfirm`, clicking `认输并退出` sets local `resigning` busy state on `认输并退出` ONLY, keeping `先离开，不认输` and `取消` immediately clickable even while resign HTTP is pending.
     - `GeometryCalibrationScreen` lighting scrim fallback lets user exit back to `GamePage` (`onBack`) if `cancelCalibration` rejects.

- [ ] **Step 2: Run targeted tests to verify RED**
  ```bash
  cd katrain/web/ui && npx vitest run src/hooks/useGameSession.test.ts src/kiosk/pages/GamePage.test.tsx
  ```

- [ ] **Step 3: Implement fixes cleanly**
  1. Define shared type-guard helper in `katrain/web/ui/src/api.ts` (or `useGameSession.ts` imported cleanly):
     ```ts
     export function isSessionGoneResponse<T extends object>(
       res: T | SessionGoneResponse | null | undefined,
     ): res is SessionGoneResponse {
       return !!res && typeof res === 'object' && 'status' in res && (res as { status?: unknown }).status === 'session_gone';
     }
     ```
     Update `useGameSession.ts:468` and `GamePage.tsx:991, 1028` to check `if (isSessionGoneResponse(result))` so OGS `{"status": "pending", "state": ...}` falls through cleanly to `setGameState(result.state)`.
  2. Update `apiPost(path, payload, token?, options?: { timeoutMs?: number })` in `katrain/web/ui/src/api.ts:573` using `AbortController` + `setTimeout(..., timeoutMs)` cleared in `finally`, and pass bounded timeouts on critical exit/confirmation calls (`resign`: `15_000`, `deleteSession`: `10_000`, `confirmLocalMove` / `visionBind` / `respondCount`: `15_000`). Ensure `confirmBilling` / paid quote confirm also bounds or aborts cleanly.
  3. In `GamePage.tsx`:
     - In the `sessionIsGameOver` effect (`GamePage.tsx:322-329`), cancel `paid.pendingQuote` (`if (paid.pendingQuote) paid.cancel()` or ref-safe cancel) when `sessionIsGameOver` becomes `true`.
     - Add `[resigningExit, setResigningExit] = useState(false)` in `GamePage.tsx` guarding ONLY the `认输并退出` button in `showExitConfirm` (`disabled={resigningExit || (onlineGame && (!myColor || onlinePhase === 'finished'))}`, resetting in `finally`), leaving `先离开，不认输` and `取消` ALWAYS enabled.
  4. In `GeometryCalibrationScreen.tsx:720-738`:
     - Ensure if `cancelCalibration()` rejects on `calib-light-scrim` (`lightError`), either `cancelCalibration` falls back to `onBack?.()` cleanly or a `返回原局` button is rendered so a failed cancel API never traps the user on the lighting pause scrim.

- [ ] **Step 4: Run FULL frontend test suite, typecheck, and BOTH Vite builds**
  ```bash
  cd katrain/web/ui && npx vitest run && npx tsc --noEmit && npm run build:kiosk-2d && npm run build
  ```
  Expected: All Vitest specs PASS, `tsc --noEmit` exits `0`, both `build:kiosk-2d` and `build` exit `0`.

- [ ] **Step 5: Commit**
  ```bash
  git add katrain/web/ui/src/api.ts katrain/web/ui/src/hooks/useGameSession.ts katrain/web/ui/src/kiosk/pages/GamePage.tsx katrain/web/ui/src/kiosk/components/vision/GeometryCalibrationScreen.tsx katrain/web/ui/src/hooks/useGameSession.test.ts katrain/web/ui/src/kiosk/pages/GamePage.test.tsx
  git commit -m "fix(ui): fix OGS pending resign misclassification and add bounded timeouts to exit/billing paths"
  ```
