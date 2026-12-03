# Inline Physical Board Replay in Report Pages Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Keep users directly inside [ReportDetailPage.tsx](file:///Users/fan/Repositories/katrain-kiosk-debug/katrain/web/ui/src/kiosk/pages/ReportDetailPage.tsx) (`/kiosk/report/:taskId`) and [KifuReportDetailPage.tsx](file:///Users/fan/Repositories/katrain-kiosk-debug/katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.tsx) (`/kiosk/kifu/:kifuId`) when clicking **`实体盘`**, resetting to move `0` (Step 1) and guiding stone placement step-by-step on the physical board (`red` for Black, `green` for White, `blue` for captures/removals), while scoping **`支招`** cleanly to physical-board state.

**Architecture:** Extract a shared React hook `useReportPhysicalBoard` that lazy-loads backend-authoritative placement steps via `BaipuAPI.load({ sgf })`, drives [usePhysicalBaipu.ts](file:///Users/fan/Repositories/katrain-kiosk-debug/katrain/web/ui/src/kiosk/hooks/usePhysicalBaipu.ts) + [physicalBaipuMachine.ts](file:///Users/fan/Repositories/katrain-kiosk-debug/katrain/web/ui/src/kiosk/hooks/physicalBaipuMachine.ts), and synchronizes confirmed stones to the report's cursor (`currentMove`). Remove `usePhysicalReportHint` from both report pages so toggling **`支招`** with **`实体盘` OFF** renders candidates **only** on the electronic board/rail (zero LED or camera side effects), while toggling **`支招`** with **`实体盘` ON** pauses recognition (`armMoves=false`, `pause=true`), turns OFF guide LEDs, and lights up to 7 saved report candidates in **steady** rainbow colors (`REPORT_HINT_LED_COLORS`); closing **`支招`** resumes recognition and restores the step guide LED automatically.

**Tech Stack:** React 19, TypeScript 5.9, Vitest + Testing Library, Vite (`npm run build`, `npm run build:smartbox-kiosk-2d`), FastAPI (`led.py` / `led_service.py` already support `HINT_COLORS` — zero backend edits).

---

## Global Constraints & Behavior Matrix

| Mode (`实体盘`) | Overlay (`支招` / `试下` / `变化`) | Electronic Board | Physical Camera / Recognition | Physical LEDs |
| :--- | :--- | :--- | :--- | :--- |
| **OFF** | OFF or ON | Normal report (ON = candidate badges 1–7 + rail) | Inactive | **Untouched** (`usePhysicalReportHint` removed from report pages) |
| **ON** | OFF (`paused=false`) | Syncs step-by-step as physical board confirms moves | Active (`visionMonitor` + `setupMode` + `expectedBoard` + `armMoves`) | Step guide: `black` (`red`), `white` (`green`), `remove` (`blue`) |
| **ON** | **`支招` ON** (`showAiMarkers && !tryMoveMode && !activeMove`) | Shows 1–7 candidates + board markers simultaneously | **Paused** (`armMoves=false`, `visionPause(true)`) | Guide LED OFF; **steady** rainbow LEDs (`red`, `hint_orange`, `hint_yellow`, `green`, `hint_cyan`, `hint_blue`, `hint_violet`) on candidate intersections (including at `final move` after `steps.length`!) |
| **ON** | **`试下` ON or `activeMove != null`** | Try-move / variation preview | **Paused** (`armMoves=false`, `visionPause(true)`) | **Cleared** (`[]`) |
| **ON -> Close `支招`** | OFF | Returns to normal cursor stone view | **Resumed** (`RESUME` -> `setupMode(before, 'restore')`, `visionPause(false)`) | Guide LED automatically re-lit |
| **OFF (Turned off / Leaving page)** | Any | Stays at current move on report page | Disarmed, unpaused, monitor stopped | **Cleared** (`LedAPI.clear()`) |

Additional hard constraints:
1. `KifuReportDetailPage` initializes `showAiMarkers` to `true` by default: clicking **`实体盘`** ON MUST reset `showAiMarkers -> false` (and `currentMove -> 0`, `tryMoveMode -> false`, `activeVariation -> null`) so the board starts in Step 1 guidance rather than paused!
2. `KifuDetailPage.tsx` (raw unanalyzed kifu replay) keeps `<PhysicalBoardButton>` routing to `/kiosk/baipu/session/...` completely untouched.
3. Preserve unrelated repo files (`katrain/web/ui/src/kiosk/__tests__/fixtures/engine_game_state.json`, `docs/superpowers/plans/2026-11-30-*.md`, `smartbox-nuitka-toolchain:arm64`).
4. Layout `1024×600` constraint: `.report-analysis-rail__notices` floats at `top: 157px` over the panel. NEVER populate `notices` during normal `await` or normal `支招` pause — render concise 1-line status in `ReportAnalysisRail`'s `candidate-head` right slot (`physicalStatus`), reserving `notices` strictly for loading/error, setup mismatch/wrong/capture, `stuck` (`重亮灯`), and camera connecting.

---

## File Map (Wave 1 Disjoint Slices -> Wave 2 Page Integration)

- **Wave 1 — Task 1 (LED Rainbow Colors, Steady Pause Mode & Lazy Vision WS):**
  - Modify: `katrain/web/ui/src/api/ledApi.ts`
  - Modify: `katrain/web/ui/src/kiosk/hooks/physicalBaipuMachine.ts`
  - Modify: `katrain/web/ui/src/kiosk/hooks/usePhysicalBaipu.ts`
  - Modify: `katrain/web/ui/src/kiosk/hooks/useVisionSync.ts`
  - Test: `katrain/web/ui/src/kiosk/hooks/physicalBaipuMachine.test.ts`, `katrain/web/ui/src/kiosk/hooks/usePhysicalBaipu.test.tsx`
- **Wave 1 — Task 2 (`useReportPhysicalBoard` Hook, Frontier Lock & Rail/Playback Controls):**
  - Create: `katrain/web/ui/src/kiosk/hooks/useReportPhysicalBoard.ts`
  - Modify: `katrain/web/ui/src/features/report/useReportDetail.ts`
  - Modify: `katrain/web/ui/src/kiosk/components/report/ReportAnalysisRail.tsx`
  - Modify: `katrain/web/ui/src/kiosk/components/report/reportRail.css`
  - Modify: `katrain/web/ui/src/kiosk/components/report/KioskReportPlayback.tsx`
  - Test: `katrain/web/ui/src/kiosk/hooks/useReportPhysicalBoard.test.tsx`, `katrain/web/ui/src/features/report/useReportDetail.test.tsx`
- **Wave 2 — Task 3 (Report Page Integration & Page Tests — runs after Wave 1 merges):**
  - Modify: `katrain/web/ui/src/kiosk/pages/ReportDetailPage.tsx`
  - Modify: `katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.tsx`
  - Test: `katrain/web/ui/src/kiosk/pages/ReportDetailPage.test.tsx`, `katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.test.tsx`

---

### Task 1: LED Rainbow Colors, Steady Pause Mode & Lazy Vision WS

**Files:**
- Modify: `katrain/web/ui/src/api/ledApi.ts:10`
- Modify: `katrain/web/ui/src/kiosk/hooks/physicalBaipuMachine.ts:37, 130-132`
- Modify: `katrain/web/ui/src/kiosk/hooks/usePhysicalBaipu.ts:18, 117, 144, 151, 176-179`
- Modify: `katrain/web/ui/src/kiosk/hooks/useVisionSync.ts:55, 103, 187, 189-196`
- Test: `katrain/web/ui/src/kiosk/hooks/physicalBaipuMachine.test.ts`, `katrain/web/ui/src/kiosk/hooks/usePhysicalBaipu.test.tsx`

**Interfaces:**
- `ledApi.ts`:
  ```ts
  export const REPORT_HINT_LED_COLORS = [
    'red',
    'hint_orange',
    'hint_yellow',
    'green',
    'hint_cyan',
    'hint_blue',
    'hint_violet',
  ] as const;
  export type ReportHintLedColor = typeof REPORT_HINT_LED_COLORS[number];
  export type LedColor = 'black' | 'white' | 'remove' | 'hint' | 'flash' | ReportHintLedColor;
  ```
- `physicalBaipuMachine.ts`:
  - `MachineEvent` `PAUSE`: `{ type: 'PAUSE'; leds: LedPoint[]; blink?: boolean }`
  - In `reduce`:
    ```ts
    case 'PAUSE': {
      const blink = e.blink !== false;
      return {
        state: { ...s, phase: 'paused', setupId: null },
        commands: [
          { kind: 'armMoves', armed: false },
          { kind: 'pause', paused: true },
          { kind: 'leds', steady: blink ? [] : e.leds, blink: blink ? e.leds : [] },
        ],
      };
    }
    ```
- `usePhysicalBaipu.ts`:
  - Add `hintBlink?: boolean;` to `PhysicalBaipuOptions` (default `true` so `BaipuSessionPage` keeps blinking white hints).
  - Fix finished-board `isDone` (`paused && !o.step && !o.next`) re-trigger race:
    - Line 141: `const verified = !paused && !!prev && k === prev.k + 1 && machineRef.current.phase === 'advancing';`
    - Both in mount (`lines 116-117`) and reconcile `keyChanged` (`lines 143-145`): when `paused && !o.step && !o.next`, skip `start(...)` and **only** `dispatch({ type: 'PAUSE', leds: o.hintLeds, blink: o.hintBlink })` (setting `prevPaused.current = paused` and returning early in reconcile). That keeps `usePhysicalBaipu` mounted cleanly as single LED/vision owner at `isDone` without re-firing `matched` or `setupMode`.
  - Pass `blink: optsRef.current.hintBlink` on all `dispatch({ type: 'PAUSE', ... })` sites.
  - Include `hintBlink ?? true` in `hintKey = JSON.stringify([hintLeds, hintBlink ?? true])` and send `{ kind: 'leds', steady: blink ? [] : optsRef.current.hintLeds, blink: blink ? optsRef.current.hintLeds : [] }` in the reactive `hintKey` effect.
- `useVisionSync.ts`:
  - Extend signature to `useVisionSync(sessionId: string | null, onBound?: (sessionId: string) => void | Promise<void>, gameId?: string | number | null, enabled = true)`.
  - Initialize `bindState` to `enabled && sessionId ? 'preparing' : 'idle'`, compare `String(gameIdRef.current)` in `handleMessage`, gate the WebSocket `useEffect` (`[sessionId, handleMessage, enabled]`) and `gameId` `useEffect` (`[sessionId, gameId, enabled]`) on `enabled`: when `!enabled`, do NOT open `new WebSocket(...)`, do NOT schedule reconnect timers, do NOT call `visionBind`/`visionUnbind`, and let cleanup reset transient state cleanly when `enabled` flips `true -> false`.

- [ ] **Step 1: Add failing unit tests for steady (`blink: false`) `PAUSE`, reactive LED updates, and `useVisionSync(..., false)`**
- [ ] **Step 2: Implement Task 1 changes across `ledApi.ts`, `physicalBaipuMachine.ts`, `usePhysicalBaipu.ts`, `useVisionSync.ts`**
- [ ] **Step 3: Run Vitest on Task 1 tests (`physicalBaipuMachine.test.ts`, `usePhysicalBaipu.test.tsx`, `BaipuSessionPage.test.tsx`)**

---

### Task 2: `useReportPhysicalBoard` Hook, Frontier Lock & Rail/Playback Controls

**Files:**
- Create: `katrain/web/ui/src/kiosk/hooks/useReportPhysicalBoard.ts`
- Modify: `katrain/web/ui/src/features/report/useReportDetail.ts:82-98, 174-179`
- Modify: `katrain/web/ui/src/kiosk/components/report/ReportAnalysisRail.tsx:15-58`
- Modify: `katrain/web/ui/src/kiosk/components/report/reportRail.css:17, 54`
- Modify: `katrain/web/ui/src/kiosk/components/report/KioskReportPlayback.tsx:8-30`
- Test: `katrain/web/ui/src/kiosk/hooks/useReportPhysicalBoard.test.tsx`, `katrain/web/ui/src/features/report/useReportDetail.test.tsx`

**Exact Behavior & Edge Cases:**
1. Pure helpers exported from `useReportPhysicalBoard.ts`:
   - `playedMovesBefore(steps: readonly BaipuStep[], stepIndex: number): number`: counts `s.kind === 'move' || s.kind === 'pass'` for `0 <= i < Math.min(stepIndex, steps.length)`.
   - `stepIndexForMove(steps: readonly BaipuStep[], moveNumber: number): number`: deterministic index of the `(moveNumber + 1)`-th step where `s.kind === 'move' || s.kind === 'pass'` (`steps.length` if fewer exist), aligning handicap setup stones (`moveNumber === 0` skips leading `AB`/`AW`/`AE`) and mid-game `AE` clears identically with `playedMovesBefore`.
2. `UseReportPhysicalBoardOptions` & `UseReportPhysicalBoardResult`:
   ```ts
   export interface PhysicalNotice {
     kind: 'loading' | 'error' | 'connecting' | 'setup' | 'wrong' | 'capture';
     message: string;
     canRelight?: boolean;
   }

   export interface UseReportPhysicalBoardOptions {
     identity: string;
     sgf: string | null | undefined;
     boardSize: number;
     currentMove: number;
     onMoveChange: (move: number) => void;
     showAiMarkers: boolean;
     tryMoveMode: boolean;
     activeMove: string | null;
     rankedCandidates: readonly RankedCandidatePoint[];
     onEnterPhysical: () => void;
   }

   export interface UseReportPhysicalBoardResult {
     enabled: boolean;
     disabled: boolean;
     disabledReason: string | undefined;
     needsCalibration: boolean;
     statusLabel: string | null;
     notice: PhysicalNotice | null;
     toggle: () => void;
     disable: () => void;
     relight: () => void;
   }
   ```
3. Hardware & Availability (`useOptionalVision()` returns `VisionContextValue | undefined`; `useOptionalGeometry()` returns `GeometryContextValue | null`):
   - `visionEnabled = !!vision?.visionStatus?.enabled`
   - `geometryConfirmed = !geoStatus || geoStatus.phase === 'disabled' || (geoStatus.phase === 'ready' && geoStatus.session_calibrated && geoStatus.capabilities.geometry_ready)`
   - `cameraReady = visionEnabled && !!vision?.visionStatus?.recognitionReady && geometryConfirmed`
   - `disabled = !sgf || boardSize !== 19 || (vision != null && !visionEnabled)`
   - `disabledReason`: `!sgf ? t('kifu:need_sgf', '这一局还没读到谱') : boardSize !== 19 ? interpolate(t('kifu:wrong_size_reason', '这是 {n} 路的谱 —— 实体盘只摆得了 19 路'), { n: boardSize }) : (vision != null && !visionEnabled) ? t('baipu:cam_none', '没接摄像头') : undefined`
   - `needsCalibration = enabled && visionEnabled && !geometryConfirmed`
   - `disable = useCallback(() => setEnabled(false), [])`
4. Lifecycle & State Synchronization (Zero WebSocket when OFF, Zero Async Races, Zero Torn Window):
   - Refs `currentMoveRef`, `stepIndexRef`, `stepsRef`, `onMoveChangeRef`, `lastSyncedMoveRef`.
   - Identity-scoped state (or synchronous reset before render when `identity` changes via `prevIdentity` ref / keyed state object `{ identity, enabled, steps, loading, loadError, stepIndex }` — NEVER a delayed `useEffect` reset that leaves 1 torn render!).
   - `toggle()`:
     - If `enabled`: `setEnabled(false);` (cleanup in `usePhysicalBaipu` disarms, unpauses, stops monitor, and clears LEDs).
     - If `!enabled` and `!disabled`: calls `onEnterPhysical()`, computes `idx = steps ? stepIndexForMove(steps, 0) : 0`, sets `lastSyncedMoveRef.current = 0`, `stepIndexRef.current = idx`, `setStepIndex(idx)`, `setEnabled(true)`.
   - Lazy `BaipuAPI.load({ sgf })` effect (dependencies `[enabled, identity, sgf, steps]` — NO `loading` in guard or deps!):
     - When `enabled && !!sgf && steps === null`: sets `cancelled = false`, `setLoading(true)`, `setLoadError(null)`, calls `BaipuAPI.load({ sgf })`.
     - On resolve (if not cancelled): `setLoading(false);` unconditionally; if `resp.board_size !== 19` set `loadError`; else compute `idx = stepIndexForMove(resp.steps, currentMoveRef.current)`, set `lastSyncedMoveRef.current = currentMoveRef.current`, `stepIndexRef.current = idx`, `setStepIndex(idx)`, `setSteps(resp.steps)`.
     - On reject (if not cancelled): `setLoading(false); setLoadError(err.message || 'load_failed');`.
     - In cleanup: `cancelled = true; setLoading(false);`.
   - Manual cursor jump while `enabled && steps`: `useEffect` on `[enabled, steps, currentMove]`: if `lastSyncedMoveRef.current !== currentMove`, set `lastSyncedMoveRef.current = currentMove`, `idx = stepIndexForMove(steps, currentMove)`, `stepIndexRef.current = idx`, `setStepIndex(idx)`, `setReconcileRevision(r => r + 1)`.
   - `onMatched` callback from `usePhysicalBaipu`: reads `s = stepsRef.current`, `idx = stepIndexRef.current`; guards `if (!s || idx >= s.length) return;`; computes `nextIdx = idx + 1`, `nextMove = playedMovesBefore(s, nextIdx)`, updates `lastSyncedMoveRef.current = nextMove`, `stepIndexRef.current = nextIdx`, `setStepIndex(nextIdx)`, calls `onMoveChangeRef.current(nextMove)`.
5. `paused`, `isDone` & Rainbow Hint LEDs (Single Owner = `usePhysicalBaipu`, Zero Separate Effect Race):
   - `isDone = !!steps && stepIndex >= steps.length`
   - `showPhysicalHints = enabled && showAiMarkers && !tryMoveMode && !activeMove`
   - `paused = showAiMarkers || tryMoveMode || !!activeMove || isDone`
   - `hintLeds: LedPoint[] = showPhysicalHints ? rankedCandidates.slice(0, REPORT_HINT_LED_COLORS.length).map((c, idx) => ({ row: c.vision_rc[0], col: c.vision_rc[1], color: REPORT_HINT_LED_COLORS[idx] })) : []`
   - `isPlaceable = !!currentStep && (currentStep.requires_placement ?? (currentStep.kind !== 'pass' && currentStep.kind !== 'clear'))`
   - `visionSync = useVisionSync(null, undefined, undefined, enabled && cameraReady)` (zero WS opened when OFF!)
   - Drive `usePhysicalBaipu({ enabled: enabled && cameraReady && !!steps, visionConnected: visionSync.connected, syncEvents: visionSync.syncEvents, identity: `${identity}:physical`, revision: reconcileRevision, k: stepIndex, step: currentStep, board: steps ? replayBaipuMatrix(steps, stepIndex, boardSize) : EMPTY_BOARD, next: nextStone, paused, hintLeds, hintBlink: false, onMatched })`. (Zero separate `isDone` LED `useEffect`!)
6. Compact UI outputs (`statusLabel` & `notice`):
   - `statusLabel`: when `!enabled`, `null`; when `loadError`, `实体盘 · 加载失败`; when `loading`, `实体盘 · 准备中`; when `visionEnabled && (!cameraReady || !visionSync.connected)`, `实体盘 · 连接中`; when `isDone`, `实体盘 · 已摆完`; when `showPhysicalHints`, `实体盘 · 支招（亮候选灯）`; when `tryMoveMode || activeMove`, `实体盘 · 暂停识子`; when `nextStone`, `实体盘 · 待摆 ${黑/白} ${gtp}`; else `实体盘 · 识别中`.
   - `notice`: `null` during clean `await`, `isDone`, `支招`/`试下` pause, `phase === 'paused'`/`'off'`, and clean initial `entry` convergence. Emit ONLY:
     - `loading` (while `BaipuAPI.load` pending),
     - `error` (`loadError`),
     - `connecting` (`visionEnabled && (!cameraReady || !visionSync.connected)`),
     - OR strictly when `cameraReady && !loading && !loadError && (physical.phase === 'setup' || physical.phase === 'await')` and (`physical.wrong !== null` || `physical.missing.length > 0 || physical.extra.length > 0` || `physical.stuck`), with `canRelight: true` when `physical.stuck`.
7. `useReportDetail.ts`:
   - Signature: `export interface UseReportDetailOptions { followFrontierRef?: { current: boolean } }` and `useReportDetail(token, taskId, enabled, options?: UseReportDetailOptions)`.
   - Store options ref cleanly without altering `refresh`'s `useCallback` dependencies: `const followFrontierRef = useRef(options?.followFrontierRef); followFrontierRef.current = options?.followFrontierRef;`.
   - At `lines 174-179`: keep `frontierRef.current = nextFrontier;`, and guard `if (followFrontierRef.current?.current !== false) setCurrentMove(nextCursor);`.
8. `ReportAnalysisRail.tsx`, `reportRail.css` & `KioskReportPlayback.tsx`:
   - `ReportAnalysisRailProps`: add `physicalStatus?: string | null;` and display `{props.physicalStatus ? <span className="report-analysis-rail__physical-status" title={props.physicalStatus}>{props.physicalStatus}</span> : props.statusVisible && ...}` inside `.report-analysis-rail__candidate-head`'s right span.
   - `reportRail.css`: add `flex: none; white-space: nowrap;` to `.report-rail-v2 .report-analysis-rail__candidate-head strong` and `.report-rail-v2 .report-analysis-rail__candidate-head > .report-analysis-rail__physical-status { min-width: 0; max-width: 55%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }`.
   - `KioskReportPlaybackProps`: add `autoPlayDisabled?: boolean;` — clear `playing` via `useEffect` whenever `autoPlayDisabled` is true (`if (!playing || autoPlayDisabled) return;`), and disable Play/Pause when `totalMoves === 0 || autoPlayDisabled`.

- [ ] **Step 1: Write `useReportPhysicalBoard.test.tsx` + `useReportDetail.test.tsx` (`followFrontierRef` + stable `refresh`) tests**
- [ ] **Step 2: Implement `useReportPhysicalBoard.ts`, `useReportDetail.ts`, `ReportAnalysisRail.tsx`, `reportRail.css`, `KioskReportPlayback.tsx`**
- [ ] **Step 3: Run `npx vitest run` on all Task 2 tests**

---

### Task 3: Integrate into ReportDetailPage & KifuReportDetailPage (Wave 2 after Wave 1 merges)

**Files:**
- Modify: `katrain/web/ui/src/kiosk/pages/ReportDetailPage.tsx`
- Modify: `katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.tsx`
- Test: `katrain/web/ui/src/kiosk/pages/ReportDetailPage.test.tsx`, `katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.test.tsx`

**Exact Edits:**
1. Remove `usePhysicalReportHint` import/call and `explicitHintTask` / `explicitHintAlbum` state from both `ReportDetailPage.tsx` and `KifuReportDetailPage.tsx`. (`支招` when `实体盘` is OFF never touches LEDs/hardware.)
2. Replace `<PhysicalBoardButton ... />` in both report pages with an inline toggle button keeping the exact `physical-board-button` class, `<PhysicalBoardIcon />`, label `实体盘`, `aria-pressed={physical.enabled}`, `disabled={physical.disabled}`, `title={physical.disabledReason ?? undefined}`, and `onClick={physical.toggle}`.
3. Instantiate `useReportPhysicalBoard` unconditionally (before any early returns) in both pages, passing `followFrontierRef` into `useReportDetail` so `2s` polls do not advance or clamp `currentMove` while `physical.enabled` is true:
   - `ReportDetailPage`:
     ```ts
     const followFrontierRef = useRef(true);
     const { ... } = useReportDetail(token, taskId, isAuthenticated, { followFrontierRef });
     const physical = useReportPhysicalBoard({
       identity: reportIdentity,
       sgf: previewData ? game?.sgf_content : undefined,
       boardSize,
       currentMove,
       onMoveChange: handleMoveChange,
       showAiMarkers,
       tryMoveMode,
       activeMove,
       rankedCandidates: candidates.ranked,
       onEnterPhysical: () => {
         followFrontierRef.current = false;
         setReplaySelection({ identity: reportIdentity, move: 0 });
         setCurrentMove(0);
         setShowAiMarkers(false);
         setTryModeState(null);
         setTryState(null);
         setActiveVariation(null);
       },
     });
     followFrontierRef.current = !physical.enabled;
     ```
   - `KifuReportDetailPage`: `identity = id != null ? `kifu:${id}` : 'kifu:none'`, `sgf = parsed ? album?.sgf_content : undefined`, `boardSize`, `currentMove = at`, `onMoveChange = selectMove`, `showAiMarkers`, `tryMoveMode`, `activeMove`, `rankedCandidates = candidates.ranked`, `onEnterPhysical = () => { if (id !== null) setSelectedPosition({ id, move: 0 }); setShowAiMarkers(false); setTryMoveMode(false); setTryMoves([]); setVariation(null); }`.
   *(Note: Also derive `boardSize` and `candidates.ranked` cleanly before any early returns using safe defaults `19` / `[]` so hook order is unconditional!)*
4. Calibration gate inside both pages:
   - If `physical.needsCalibration`, render `<GeometryCalibrationScreen t={t} backLabel={t('report:back_report', '返回报告')} onBack={physical.disable} title={t('baipu:guard_title', '先标定棋盘')} sub={t('baipu:guard_sub_camera', '摆谱识子要先让摄像头看清盘面')} requireRecognition />`.
5. Wire `physicalStatus={physical.statusLabel}` on `<ReportAnalysisRail>`, `autoPlayDisabled={physical.enabled}` on `<KioskReportPlayback>`, and render `physical.notice` in `notices` (with a `重亮灯` button calling `physical.relight` when `physical.notice.canRelight` is true).
6. Update `ReportDetailPage.test.tsx` and `KifuReportDetailPage.test.tsx`:
   - Verify clicking `支招` while `实体盘` is OFF never calls `LedAPI.points`, `LedAPI.clear`, or `API.hintShow` (electronic screen only!).
   - Verify clicking `实体盘` stays on the report page (does NOT navigate to `/kiosk/baipu/session/...`), sets `aria-pressed="true"`, resets `currentMove` to `0`, resets `KifuReportDetailPage`'s default `showAiMarkers` to `false`, lights Step 1 red LED, advances on confirmed stone, pauses + lights steady rainbow LEDs when `支招` is opened, and resumes recognition + guide LED when `支招` is closed.
   - Verify non-19x19 remains disabled and `KifuDetailPage` still uses `<PhysicalBoardButton>`.

- [ ] **Step 1: Update `ReportDetailPage.test.tsx` & `KifuReportDetailPage.test.tsx` (failing first)**
- [ ] **Step 2: Implement `ReportDetailPage.tsx` & `KifuReportDetailPage.tsx` changes**
- [ ] **Step 3: Run full Vitest suite + `npm run build` + `npm run build:smartbox-kiosk-2d`**
