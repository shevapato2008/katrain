# Board, Sound, and Physical LED Synchronization Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate noticeable perceptual latency and race conditions separating **electronic board stone rendering**, **`"哒"` stone sound playback**, and **physical LED lighting** across **Baipu**, **Report (Personal & Kifu)**, **Tsumego**, and **Play / Online / PvP**.

**Architecture:**
1. **Zero-Latency Shared Audio Engine:** Replace cold HTML5 `<audio>` decoding/cloning with a pre-fetched, pre-decoded Web Audio API (`AudioContext` + `AudioBufferSourceNode`) engine unlocked on startup/gesture, keeping a test-compatible HTML5 `<audio>` fallback when `AudioContext` is absent or suspended (preserving jsdom unit test harnesses). Trigger physical report move sounds synchronously on match alongside `onMoveChange` (suppressing duplicate post-render `useReplayStoneSound` firing) and keep Play paint-sound synchronization crisp without cold-decode spikes or `< 300ms` dedup drops on node-associated moves.
2. **Event-Driven `/ws/vision` & Filtered State Updates:** Decouple `/ws/vision` WebSocket send/receive loops into concurrent tasks (without swallowing unexpected exceptions), wake `_vision_event_pump` immediately via an `asyncio.Event` signalled when `InProcessVisionWorker._emit_event` emits events, emit `vision_status` over WS only when meaningful status fields change, filter `vision_status` / `pong` from triggering `syncEvents` churn in `useVisionSync`, guard `VisionContext` and `GeometryContext` state setters (deep equality including `progress`/`metrics` and null-error branch identity) + provider values with `useMemo`, and wrap `GoBoardSvg` in `React.memo` comparing its real props.
3. **Non-Blocking FastAPI Event Loop:** Offload blocking `capture.read_frame()`, `_downscale()`, perspective warp, and `cv2.imencode(".jpg", ...)` inside `geometry.py` (`geometry_stream`, `geometry_warped_stream`, `geometry_snapshot`, `geometry_layout`) via `asyncio.to_thread(...)` so streaming no longer starves `/api/v1/led/*`, `/api/v1/vision/*`, and `/health`.
4. **Atomic Baipu/Report Monitor Step + Parallel LED Sync + Blink Queue Serialization + Monitor `illegal_change` Suppression + Backlit Stone Unfreeze:** Add `POST /api/v1/vision/monitor-step` to coalesce disarm/expected-board/re-arm cleanly, dispatch `LedAPI.points` in parallel with `API.visionMonitorStep` inside `usePhysicalBaipu` (removing the multi-step REST waterfall + intermediate `ledClear()` flicker on `finish()`), serialize all LED commands and the `450ms` `BLINK_MS` interval under `ledTailRef` + `genRef`, track accepted monitor moves inside `SyncStateMachine` (`_monitor_accepted`) without touching `_confirmed_move` (so `has_confirmed_move` stays `False`) while setting `claimed_this_frame` in `worker_inprocess.py` and `worker.py` to stop the monitor-mode `illegal_change` storm, recalibrate `repvgg_grid19` thresholds in `vision_profiles.json` / `model_profiles.py` (`0.50 / 0.35 / 0.20 / 0.60 / 0.80`) so LED-backlit stones confirm reliably without hovering below threshold, and handle `ambiguous_stone` for `s.next` during `phase === 'await'` in `physicalBaipuMachine.ts` / `usePhysicalBaipu.ts` (clearing glare LED with `relightLater(3000)`) so near-threshold backlit stones unfreeze immediately.
5. **Event-Driven, Non-Blocked Play / PvP Orchestrator:** Wake `PhysicalPlayOrchestrator._run()` immediately via a loop-bound `asyncio.Event` (`_wake_event`, thread-safe across AI worker threads and event loop), emit placement/known-removal LEDs immediately via `LedPlanner.plan_without_observation()` when an authoritative digital move advances `expected` even if camera `observed is None` (only updating `_observed_once` and capture removal completion when a real `observed` frame arrives), and preempt non-blocking `_attention_task` cleanly when authoritative game state advances — while preserving `pvp_local` LED-off behavior and existing capture/removal safety invariants.
6. **Direct Tsumego Removing/Replying LED Sync & Flash Serialization:** Emit initial LED guidance immediately on `removing` (physical wrong move) and `BOARD_SETTLED` (AI reply in `replying` using `evt.board.length` bounds) without waiting for a worker `SETUP_PROGRESS` round-trip over `/ws/vision`, and route `LedAPI.points` / `LedAPI.clear` and the `450ms` flash interval through a unified 0-microtask-when-idle, generation-guarded LED serialization queue (`ledGenRef`).

**Tech Stack:** Python 3.11 / 3.13 (FastAPI, asyncio, NumPy, OpenCV, Pytest), React 18 / TypeScript / Vite / Vitest, Web Audio API (`AudioContext`, `AudioBufferSourceNode`).

---

## Global Constraints & Safety Invariants

1. **Test-First Discipline:** Every task MUST follow strict Red-Green-Refactor TDD. Never edit production behavior before writing or updating the failing test that demonstrates the target gap or invariant.
2. **Preserve Existing Safety Contracts:**
   - Monitor mode (`worker_inprocess.py`, `worker.py`, `sync.py`) MUST keep `worker._sync.has_confirmed_move == False` (verified by `test_monitor_confirmation_remains_a_dict_without_single_point_ownership`), and `diff_count` MUST remain unmasked so `sync.py:651` versioned `SYNCED` ack logic is unaffected.
   - `pvp_local` MUST keep physical LEDs OFF (`physical_play_orchestrator.py`).
   - `_observed_once`, `_removal_pending`, and `_extra_counts` in `LedPlanner` MUST ONLY mutate on a real `observed` camera frame, never on `observed is None`.
   - `if state.get("end_result"):` MUST run BEFORE checking `observed is None` in `_tick_once()`, and when `observed is None` and `plan.points` is empty, do NOT clear existing lamps prematurely (avoid blinking during brief hand occlusion).
   - `usePhysicalBaipu` and `usePhysicalTsumego` MUST check their monotonic generation tokens (`genRef` / `ledGenRef`) before issuing queued hardware/LED API calls and abort stale turns cleanly.
   - `_vision_event_pump` MUST handle minimal test `app.state` namespaces lacking `vision_pump_wake` / `vision_pump_loop` via `getattr` fallback (`tests/test_vision_pump.py`), and `server.py` lifespan MUST guard `getattr(vision, "set_event_notify", None)` so fake `VisionService` stubs in `tests/web_ui/test_board_lifespan_camera_degraded.py` never fail.
3. **Formatting & Linting:** All modified Python files MUST pass `black --check -l 120`. TypeScript build (`npm run build`) and Vitest suite (`npm test -- --run`) MUST pass cleanly with zero TypeScript errors.
4. **Execution Environment:** Run all commands inside worktree `/Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync`. Python runtime: `/Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python` and `/opt/miniconda3/envs/py311_smartbox/bin/python`. Frontend runtime: `cd katrain/web/ui && npx vitest run ...`.
5. **Do NOT commit or touch `katrain/web/static/assets/`, `index.html`, or `static-kiosk-2d/`** (they are gitignored and built by Docker / deploy scripts), though verify `npm run build` and `npm run build:smartbox-kiosk-2d` succeed cleanly before final handoff.

---

## Execution Waves & File Ownership

- **Wave 1 (Parallel — Disjoint Files):**
  - **Task 1:** Frontend Audio Engine & Instant Board-Sound Sync (`soundEngine.ts`, `useSound.ts`, `audioPrefs.ts`, `useGameSession.ts`, `useSessionBase.ts`, `useReplayStoneSound.ts`, `useReportPhysicalBoard.ts` sound option, `ReportDetailPage.tsx`, `KifuReportDetailPage.tsx`, tests)
  - **Task 3:** Event-Loop JPEG Offload (`katrain/web/api/v1/endpoints/geometry.py`, `tests/test_geometry_api.py`)
  - **Task 5:** Play / PvP Event-Driven `PhysicalPlayOrchestrator` (`katrain/web/core/physical_play.py`, `katrain/web/core/physical_play_orchestrator.py`, `tests/test_physical_play.py`, `tests/test_physical_play_orchestrator.py`)
- **Wave 2 (Sequential — after Task 1):**
  - **Task 2:** Event-Driven `/ws/vision` + Filtered Status + React/SVG Render Storm Elimination (`katrain/web/server.py`, `katrain/vision/service.py` wakeup hook, `katrain/vision/worker_inprocess.py` `_on_event_notify`, `tests/test_vision_pump.py`, `useVisionSync.ts`, `VisionContext.tsx`, `GeometryContext.tsx`, `GoBoardSvg.tsx`, `BaipuSessionPage.tsx`, frontend tests)
- **Wave 3 (Parallel — Disjoint Files, after Wave 2):**
  - **Task 4:** Baipu/Report Atomic Monitor Step, Parallel LED Sync, Blink Queue Serialization, Monitor `illegal_change` Suppression, & Backlit Stone Unfreeze (`katrain/vision/models/vision_profiles.json`, `katrain/vision/model_profiles.py`, `katrain/vision/sync.py`, `katrain/vision/service.py`, `katrain/vision/worker_inprocess.py`, `katrain/vision/worker.py`, `katrain/web/api/v1/endpoints/vision.py`, `api.ts`, `physicalBaipuMachine.ts`, `usePhysicalBaipu.ts`, tests incl. `test_model_profiles.py`, `test_worker_safety.py`, `ReportDetailPage.test.tsx`, `KifuReportDetailPage.test.tsx`)
  - **Task 6:** Tsumego Direct Removing/Replying LED Sync & Flash Serialization (`physicalTsumegoMachine.ts`, `physicalTsumegoMachine.test.ts`, `usePhysicalTsumego.ts`, `usePhysicalTsumego.test.tsx`)

---

### Task 1: Zero-Latency Shared Web Audio Engine & Instant Board-Sound Sync

**Files:**
- Create: `katrain/web/ui/src/utils/soundEngine.ts`
- Create: `katrain/web/ui/src/utils/soundEngine.test.ts`
- Modify: `katrain/web/ui/src/utils/audioPrefs.ts` & `katrain/web/ui/src/utils/audioPrefs.test.ts`
- Modify: `katrain/web/ui/src/hooks/useSound.ts` & `katrain/web/ui/src/hooks/useSound.test.tsx`
- Modify: `katrain/web/ui/src/hooks/useGameSession.ts` & `katrain/web/ui/src/hooks/useGameSession.sound.test.tsx`
- Modify: `katrain/web/ui/src/hooks/useSessionBase.ts` & `katrain/web/ui/src/hooks/useSessionBase.sound.test.tsx`
- Modify: `katrain/web/ui/src/hooks/useReplayStoneSound.ts` & `katrain/web/ui/src/hooks/useReplayStoneSound.test.tsx`
- Modify: `katrain/web/ui/src/kiosk/hooks/useReportPhysicalBoard.ts` & `katrain/web/ui/src/kiosk/hooks/useReportPhysicalBoard.test.tsx`
- Modify: `katrain/web/ui/src/kiosk/pages/ReportDetailPage.tsx` & `katrain/web/ui/src/kiosk/pages/ReportDetailPage.test.tsx`
- Modify: `katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.tsx` & `katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.test.tsx`

- [ ] **Step 1: Write failing tests for Web Audio pre-decoded buffer playback, unlock, stop handles, and HTML5 fallback**
  1. Create `katrain/web/ui/src/utils/soundEngine.test.ts` testing:
     - When `window.AudioContext` (or `webkitAudioContext`) is available and `state === 'running'`, `preloadSoundUrl(url)` fetches and calls `decodeAudioData(arrayBuffer)`, and subsequent `playSoundUrl(url, volume)` creates `AudioBufferSourceNode`, sets `.buffer`, wires gain at `volume`, calls `.start(0)` **synchronously without instantiating `new Audio(...)`**, and returns an active stop handle whose `stop()` halts playback cleanly.
     - When `AudioContext` is `suspended`, `playSoundUrl` calls `ctx.resume()`, falls back to cached HTML5 `<audio>` for that immediate call without blocking or throwing, and installs one-time passive user-gesture unlock listeners (`pointerdown` / `keydown` / `touchstart`) when `unlockAudioEngine()` runs.
     - When `AudioContext` is `undefined` (jsdom / legacy), `playSoundUrl` handles test mocks cleanly: refreshes cached entries when `!(cached instanceof Audio)` across test stubs, reuses `cached` whenever `cached.paused || cached.ended || typeof cached.cloneNode !== 'function'`, and clones via `cloneNode()` only when `cloneNode` exists and playback may overlap.
  2. In `useGameSession.sound.test.tsx`: verify `after_node_id` node-associated stone sounds back-to-back within `< 300ms` (e.g. human move + instant AI reply on consecutive nodes) BOTH play without being dropped by the 300ms `lastSoundRef` guard!
  3. In `useReportPhysicalBoard.test.tsx`, `ReportDetailPage.test.tsx`, and `KifuReportDetailPage.test.tsx`: verify that on physical `MOVE_CONFIRMED` for a `'move'` step where `nextMove > prevMove`, `onMatchedSound` / `playSound('stone')` fires synchronously alongside `onMoveChange(nextMove)` AND does **not** double-play when the post-render `useReplayStoneSound` effect runs for that cursor (and does NOT leak `suppressCursorRef` on `setup`/`clear`/non-advancing steps)! Also verify manual forward/backward clicks keep playing via `useReplayStoneSound`.

- [ ] **Step 2: Run failing tests (Red check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync/katrain/web/ui && npx vitest run src/utils/soundEngine.test.ts
  ```
  Expected: FAIL (`soundEngine.ts` missing).

- [ ] **Step 3: Implement `soundEngine.ts` and integrate across audio hooks**
  1. In `katrain/web/ui/src/utils/soundEngine.ts`:
     - Export `hasWebAudio()`, `unlockAudioEngine()`, `preloadSoundUrl(url: string)`, `playSoundUrl(url: string, volume?: number, options?: { singleton?: boolean }): SoundPlaybackHandle | null`, `getOrCreateHtmlAudio(url: string): HTMLAudioElement | null`, and `resetSoundEngineForTests()`.
     - Singleton `AudioContext` lazy creation (`window.AudioContext || window.webkitAudioContext`), guarded cleanly (`try/catch`), with `decodeAudioData` buffer cache + in-flight fetch `Map<string, Promise<AudioBuffer | null>>` (requires `typeof fetch === 'function'`, catching errors silently).
     - Web Audio fast path: if `ctx && ctx.state === 'running'`, look up decoded `AudioBuffer`:
       - Create `BufferSource` + `GainNode` (`gain.value = volume`), connect -> `ctx.destination`, `source.start(0)`, return handle `{ stop: () => { try { source.stop(); source.disconnect(); } catch {} } }`.
       - In `singleton` mode (`countdownbeep`), track active `activeSingletons` handle/state per URL so overlapping calls while active are suppressed, clearing on `onended` / `stop()`.
     - HTML5 fallback path (`htmlCache = new Map<string, HTMLAudioElement>()`):
       - Check `const stale = cached && typeof Audio === 'function' && !(cached instanceof Audio);` so stubbed `MockAudio` classes across vitest tests never reuse stale class instances across suites without `vi.resetModules()`.
       - Reuse `cached` whenever `cached.paused || cached.ended || typeof cached.cloneNode !== 'function'` (fixes `TypeError: cached.cloneNode is not a function` on `useGameSession.sound.test.tsx` / `useSessionBase.sound.test.tsx`'s minimal `MockAudio`, while preserving `FakeAudio` instance counts in `useSound.test.tsx`: `stone1.wav` 3, `capturing.wav` 2, `countdownbeep.wav` 1, `volume === 0.5`).
  2. Update `katrain/web/ui/src/hooks/useSound.ts`:
     - Keep synchronous `preloadSounds()` populating ONLY the active `SOUND_FILES` (including resolved stone tone) in `htmlCache` when `hasWebAudio()` is false so `countdown()` and `FakeAudio.instances` in `useSound.test.tsx` match 100% — and eagerly `preloadSoundUrl(...)` Web Audio buffers for `SOUND_FILES` + `stone1..5.wav` ONLY when `hasWebAudio()` is true!
     - Store active stop handle per `SoundName` (so `stop('countdownbeep')` / unmount stops Web Audio `AudioBufferSourceNode` immediately just like HTML5 `audio.pause()`).
     - Keep `unlock()` calling `unlockAudioEngine()` AND executing the silent `countdown` HTML5 prime whenever `ctx?.state !== 'running'` (`useSound.test.tsx:91-115`).
  3. Update `katrain/web/ui/src/utils/audioPrefs.ts`:
     - Route `previewStoneSound` through `soundEngine.ts` (preloading selected style into Web Audio cache too).
  4. Update `katrain/web/ui/src/hooks/useGameSession.ts` and `katrain/web/ui/src/hooks/useSessionBase.ts`:
     - Preload stone/capture/etc. URLs through `soundEngine.ts` and route sound playback through `playSoundUrl(url, volume)`.
     - Preserve `2x rAF` paint synchronization (`useGameSession.sound.test.tsx` asserts it explicitly in 9 tests), AND scope the 300ms `lastSoundRef` dedup ONLY to legacy un-node-associated WS sound frames (`afterNodeId === undefined`) so consecutive node-associated human/AI moves `< 300ms` apart are never swallowed!
  5. Update `katrain/web/ui/src/hooks/useReplayStoneSound.ts`, `katrain/web/ui/src/kiosk/hooks/useReportPhysicalBoard.ts`, `katrain/web/ui/src/kiosk/pages/ReportDetailPage.tsx`, and `katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.tsx`:
     - Add optional `onMatchedSound?: (nextMove: number) => void` to `useReportPhysicalBoard.ts`, called ONLY when `matchedStep?.kind === 'move' && nextMove > prevMove`, right next to single-arg `onMoveChangeRef.current(nextMove)`.
     - Add optional `suppressCursorRef?: React.MutableRefObject<number | null>` to `useReplayStoneSound.ts`: when `cursor === suppressCursorRef.current`, consume/clear the ref and skip duplicate `playSound('stone')`. Also clear `suppressCursorRef.current = null` on `!ready`, `identity` change, or any `cursor` change where it didn't match so stale values never leak.
     - Wire `onMatchedSound` + `suppressReplaySoundMoveRef` in `ReportDetailPage.tsx` and `KifuReportDetailPage.tsx`.

- [ ] **Step 4: Run targeted & related frontend tests (Green check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync/katrain/web/ui && npx vitest run src/utils/soundEngine.test.ts src/utils/audioPrefs.test.ts src/hooks/useSound.test.tsx src/hooks/useGameSession.sound.test.tsx src/hooks/useSessionBase.sound.test.tsx src/hooks/useReplayStoneSound.test.tsx src/kiosk/hooks/useReportPhysicalBoard.test.tsx src/kiosk/pages/ReportDetailPage.test.tsx src/kiosk/pages/KifuReportDetailPage.test.tsx
  ```
  Expected: ALL PASS.

- [ ] **Step 5: Commit Task 1 cleanly**
  `git commit` Task 1 changes on `feat/board-sound-led-sync`.

---

### Task 3: Offload Synchronous JPEG Encoding & Capture Read off FastAPI Event Loop (Wave 1 Parallel)

**Files:**
- Modify: `katrain/web/api/v1/endpoints/geometry.py`
- Modify: `tests/test_geometry_api.py`

- [ ] **Step 1: Write failing test verifying MJPEG streaming does not block uvicorn's asyncio event loop**
  In `tests/test_geometry_api.py`:
  Do **not** use sync `TestClient` (which creates its own portal thread); instead drive `geometry_stream(...)` / `geometry_warped_stream(...)` `StreamingResponse.body_iterator` directly on the asyncio test loop (or use `httpx.AsyncClient(transport=httpx.ASGITransport(app=app), ...)`) alongside a `capture.read_frame()` / `_encode_warped_frame` stub that runs `time.sleep(0.25)`, and assert a concurrent coroutine on the same event loop completes in `< 0.05s` while streaming encodes frames in a worker thread! Check `geometry_snapshot` and `geometry_layout` similarly.

- [ ] **Step 2: Run failing test (Red check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m pytest tests/test_geometry_api.py -v
  ```
  Expected: New concurrency non-blocking test FAILS because synchronous `capture.read_frame()` / `cv2.imencode` blocks the event loop > 0.20s.

- [ ] **Step 3: Implement `asyncio.to_thread` offload in `geometry.py`**
  1. Add synchronous helpers in `katrain/web/api/v1/endpoints/geometry.py`:
     - `_capture_and_encode_stream_frame(capture, scale: int) -> bytes | None`: reads `capture.read_frame()`, checks `frame is not None`, downscales via `_downscale(frame, scale)`, encodes `cv2.imencode(".jpg", ..., [cv2.IMWRITE_JPEG_QUALITY, 65])`, returns `jpeg.tobytes() if ok else None`.
     - `_capture_and_encode_warped_frame(capture, lock, scale: int) -> bytes | None`: reads `capture.read_frame()`, returns `_encode_warped_frame(frame, lock, scale)` if `frame is not None` else `None`.
     - Extract sync helpers for `geometry_snapshot` (`245-296`) and `geometry_layout` (`299-344`) wrapping `capture.read_frame()` + image encoding / layout geometry transforms.
  2. Update `geometry_stream` (`227-242`), `geometry_warped_stream` (`346-360`), `geometry_snapshot`, and `geometry_layout` to `await asyncio.to_thread(...)` cleanly. Preserve exact HTTP status codes, headers, JPEG quality (`65`), error handling, and disconnection checks!

- [ ] **Step 4: Run `tests/test_geometry_api.py` and verify Black formatting (Green check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m pytest tests/test_geometry_api.py -v && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m black --check -l 120 katrain/web/api/v1/endpoints/geometry.py tests/test_geometry_api.py
  ```
  Expected: ALL PASS.

- [ ] **Step 5: Commit Task 3 cleanly**
  `git commit` Task 3 changes on `feat/board-sound-led-sync`.

---

### Task 5: Event-Driven, Non-Blocked Play / Online / PvP `PhysicalPlayOrchestrator` (Wave 1 Parallel)

**Files:**
- Modify: `katrain/web/core/physical_play.py`
- Modify: `katrain/web/core/physical_play_orchestrator.py`
- Modify: `tests/test_physical_play.py`
- Modify: `tests/test_physical_play_orchestrator.py`

- [ ] **Step 1: Write failing tests for immediate wakeup, `observed is None` placement LEDs, and attention preemption**
  1. In `tests/test_physical_play.py`:
     - Test `LedPlanner.plan_without_observation(expected)`:
       - Returns `to_place` for guided/setup stones not in `_observed_once` and `to_remove` equal to `_removal_pending` (NO speculative debounced extras!).
       - Does **NOT** mutate `_observed_once`, `_removal_pending`, or `_extra_counts`.
       - Subsequent `tick(expected, observed)` still requires physical confirmation before satisfying `_observed_once` and clearing `_removal_pending`.
  2. In `tests/test_physical_play_orchestrator.py`:
     - **Immediate wakeup (`_wake_event`)**: Configure large `tick_interval_s` (e.g. `10.0`), start orchestrator `_run()`, let initial tick settle, call `on_game_state(new_ai_move_state)` (both on-loop AND via `asyncio.to_thread` cross-thread call to prove `call_soon_threadsafe` works!), and assert AI move placement LED arrives in `< 0.15s` instead of waiting `10.0s`! Also verify reusing one orchestrator instance across separate `on_bind` / `asyncio.run(...)` calls resets `_wake_event` cleanly on the current loop.
     - **Immediate emission when `observed is None`**: Set camera `observed=None` (`still=0`/transient frame drop) when an AI move advances `expected` on an `AI vs Human` / `pvp_online` / `pvp_lobby` bound game -> assert `_tick_once()` / orchestrator emits the AI move placement LED immediately, while NOT marking `_observed_once`, NOT incrementing reminder lag timers, and preserving `_removal_pending` until a real `observed` frame arrives! Verify `end_result` STILL clears LEDs even when `observed is None`, verify `observed is None` with empty `plan.points` leaves existing lamps untouched, and verify `pvp_local` still keeps LEDs OFF even on digital advance.
     - **Attention preemption**: Show `attention` blink task (`attention_timeout_s=3.0`), then deliver `on_game_state(new_ai_move_state)` advancing the board position -> assert `_attention_task` is cancelled/preempted immediately and the new AI placement LED emits in `< 0.15s` without waiting 3.0s! (While keeping existing `TestAttention` unbind/manual tick tests green!).

- [ ] **Step 2: Run failing tests (Red check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m pytest tests/test_physical_play.py tests/test_physical_play_orchestrator.py -v
  ```
  Expected: New latency/preemption/unobserved tests FAIL.

- [ ] **Step 3: Implement `LedPlanner.plan_without_observation` & event-driven `PhysicalPlayOrchestrator`**
  1. In `katrain/web/core/physical_play.py`:
     - Add `LedPlanner.plan_without_observation(self, expected: np.ndarray) -> LedPlan`: compute `to_place = {p for r, c in zip(*np.nonzero(expected != EMPTY)) if (p := (int(r), int(c))) not in self._observed_once and self._needs_guidance(expected, p)}`, `to_remove = set(self._removal_pending)`, format `points` using `STONE_LED_COLOR` + `"remove"`, return `LedPlan(points=points, caught_up=not to_place and not self._removal_pending, to_place=to_place, to_remove=to_remove)` without mutating `_observed_once`, `_removal_pending`, or `_extra_counts`.
  2. In `katrain/web/core/physical_play_orchestrator.py`:
     - Store `self._wake_event: Optional[asyncio.Event] = None` and `self._loop: Optional[asyncio.AbstractEventLoop] = None` in `__init__` (never instantiate `asyncio.Event()` in `__init__`). Initialize/reset `_wake_event` and `_loop` lazily on the running loop in `on_bind` (when a running loop exists) and `_run()`, guarding `_wake()` against `loop is None or loop.is_closed()`.
     - Call `self._wake()` in `on_game_state`, `on_bind`, `resync`, `_end_attention`, `dismiss_attention` (if any), `clear_engine_error`, `clear_awaiting_removal`, `dismiss_hint`.
     - Replace `await asyncio.sleep(self.config.tick_interval_s)` in `_run()` with: clear `event.clear()` **before** `_tick_once()` + wait with `await asyncio.wait_for(event.wait(), timeout=self.config.tick_interval_s)` catching `asyncio.TimeoutError` (preserving existing pause/sleep branches!).
     - In `_apply_game_state(state)`: check `prev_identity != (None, None) and next_identity != prev_identity` BEFORE discarding old identity, and preempt active `_attention_task` / call `dismiss_attention()` ONLY **after** updating `ended` / `PAUSE_REASON_GAME_OVER` / `local_confirm` state (since `dismiss_attention()` synchronously triggers `_end_attention()` -> `_tick_once()`!).
     - In `_tick_once()`:
       - Keep `pvp_local` LED-off handling intact (`301-311, 621-624`), AND check `if state.get("end_result"):` **BEFORE** `observed = self._vision.get_detected_board()` so ended games (including `awaiting_count=True` + `end_result`) clear lamps even if `observed is None`!
       - Compute `expected = ...` and call `self._planner.set_context(...)` + `self._planner.on_expected(expected)` BEFORE checking `observed is None`!
       - If `observed is None`: compute `plan = self._planner.plan_without_observation(expected)`. If `plan.points` is non-empty (and no active blocking attention/hint/error owns the lamps), call `self._set_caught_up(plan.caught_up)` + `self._apply_points(plan.points)` and return **before** `self._maybe_remind(plan)` (so lag reminder timers do not advance without real camera frames). If `plan.points` is empty, return without disturbing lamps until `observed` returns.

- [ ] **Step 4: Run tests & Black formatting check (Green check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m pytest tests/test_physical_play.py tests/test_physical_play_orchestrator.py tests/test_physical_move_safety_acceptance.py -v && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m black --check -l 120 katrain/web/core/physical_play.py katrain/web/core/physical_play_orchestrator.py tests/test_physical_play.py tests/test_physical_play_orchestrator.py
  ```
  Expected: ALL PASS.

- [ ] **Step 5: Commit Task 5 cleanly**
  `git commit` Task 5 changes on `feat/board-sound-led-sync`.

---

### Task 2: Event-Driven `/ws/vision` + Filtered Broadcasts & SVG Re-Render Elimination (Wave 2)

**Files:**
- Modify: `katrain/vision/worker_inprocess.py` (`set_event_notify` / `_on_event_notify` hook in `_emit_event`)
- Modify: `katrain/vision/service.py` (store `_event_notify`, forward in `set_event_notify()` and `start()` guarded for subprocess worker compatibility)
- Modify: `katrain/web/server.py` (`vision_websocket` split reader/writer + diff-filtered `vision_status`, `_vision_event_pump` `asyncio.Event` wake, `notify_vision_pump`, guarded `set_event_notify` in lifespan)
- Modify: `tests/test_vision_pump.py` (add event-driven wake & `/ws/vision` concurrent non-blocking push + filtered `vision_status` tests while preserving `SimpleNamespace` compatibility)
- Modify: `katrain/web/ui/src/kiosk/hooks/useVisionSync.ts` & `useVisionSync.test.ts` & `useVisionSync.test.tsx`
- Modify: `katrain/web/ui/src/kiosk/context/VisionContext.tsx` & create `katrain/web/ui/src/kiosk/context/VisionContext.test.tsx`
- Modify: `katrain/web/ui/src/kiosk/context/GeometryContext.tsx` & `GeometryContext.test.tsx`
- Modify: `katrain/web/ui/src/kiosk/shell/GoBoardSvg.tsx` & `GoBoardSvg.test.tsx`
- Modify: `katrain/web/ui/src/kiosk/pages/BaipuSessionPage.tsx` (memoize `pending` prop at line 770)

- [ ] **Step 1: Write failing backend & frontend tests**
  1. Backend (`tests/test_vision_pump.py`):
     - Test `/ws/vision`: after initial `vision_status` snapshot on connect, while client does NOT send anything, pushing an event into client's queue wakes the WebSocket sender in `< 0.05s` (previously blocked up to `0.5s` inside `receive_json(timeout=0.5)`!). Also test unchanged `vision_status` is NOT resent repeatedly, while meaningful changes (e.g. `pose_locked`, `sync_state`, `bound_session_id`, `recognition_ready`, `camera_connected`, `led_connected`) ARE sent, and client `{"type": "ping"}` triggers `{"type": "pong"}` immediately without interfering with outgoing events! Ensure unexpected non-dict JSON frames don't crash `_receiver`.
     - Test `_vision_event_pump`: wakes immediately when `vision_pump_wake.set()` is triggered (sub-50ms instead of `0.1s` sleep), AND works cleanly when `app.state` lacks `vision_pump_wake` (existing tests preserved!). Also run `tests/web_ui/test_board_lifespan_camera_degraded.py` to verify guarded `set_event_notify` does not break fake `VisionService` stubs.
  2. Frontend (`useVisionSync.test.ts`/`tsx`, `VisionContext.test.tsx`, `GeometryContext.test.tsx`, `GoBoardSvg.test.tsx`):
     - `useVisionSync`: receiving repeated `'vision_status'` and `'pong'` messages does **NOT** append to `syncEvents`, does **NOT** change `latestEvent`, and does **NOT** change `syncEvents` array identity! Only real sync/move/setup/diagnostic events update `syncEvents`/`latestEvent`.
     - `VisionContext` & `GeometryContext`: identical polling responses preserve state & context value object references; unchanged error-state catch branches return `previous` identically; changing nested `progress` or `metrics` in `GeometryStatus` DOES update state!
     - `GoBoardSvg`: verify `React.memo` with `areGoBoardPropsEqual` skips re-render when passing equivalent `size`, `last`, `ghostFor`, `muted`, `label`, `black`, `white`, `ghost`, `atari`, `remove`, `hint`, `highlights`, `pending`, `window`, `numbers`, `letters`, `shapes` (even with new array/record object instances), while re-rendering whenever ANY of those real props (including `numbers`, `letters`, `shapes`, `window`, `highlights`, `pending`) changes!

- [ ] **Step 2: Run failing tests (Red check)**
  Run backend `pytest tests/test_vision_pump.py` and frontend `npx vitest run ...`. Expected: New assertions FAIL.

- [ ] **Step 3: Implement backend `/ws/vision` & `_vision_event_pump`, and frontend memoization/filtering**
  1. Backend (`worker_inprocess.py`, `service.py`, `server.py`):
     - In `worker_inprocess.py`: add `_on_event_notify: Optional[Callable[[], None]] = None` + `set_event_notify(cb)`, invoking `cb()` inside `_emit_event` (`try/except` non-fatal).
     - In `service.py`: store `self._event_notify = None`, implement `set_event_notify(cb)` which stores `self._event_notify = cb` and forwards via `fn = getattr(self._worker, "set_event_notify", None); if callable(fn): fn(cb)` — and ALSO re-apply `self._event_notify` at the end of `start()` (when `self._worker` is created after config/startup)!
     - In `server.py`:
       - Initialize `app.state.vision_pump_wake = asyncio.Event()` & `app.state.vision_pump_loop = asyncio.get_running_loop()` in lifespan (`server.py:1018`), registering safely:
         ```python
         set_notify = getattr(vision, "set_event_notify", None)
         if callable(set_notify):
             set_notify(lambda: _notify_vision_pump(app))
         ```
       - In `_vision_event_pump(app)`: read `wake = getattr(app.state, "vision_pump_wake", None)`; call `wake.clear()` **before** `vision.poll_events()`, process/broadcast events (`_json_safe`), then wait via `await asyncio.wait_for(wake.wait(), timeout=0.1)` (catching `TimeoutError`) or `await asyncio.sleep(0.05)` if `wake is None`.
       - In `vision_websocket(websocket)`:
         - Register `queue = asyncio.Queue()` in `app.state.vision_ws_clients[websocket] = queue`.
         - Send initial `vision_status` snapshot on connect (`last_status = initial_payload`).
         - Split into `_sender()` and `_receiver()`:
           - `_receiver()` reads `msg = await websocket.receive_json()`. Guard `if isinstance(msg, dict) and msg.get("type") == "ping":` and put `{"_ws_pong": True}` into `queue` (only ONE coroutine ever writes to `websocket`!). Exit cleanly on `WebSocketDisconnect`.
           - `_sender()` awaits `item = await asyncio.wait_for(queue.get(), timeout=2.0)` (catching `TimeoutError` for periodic diff check); handles `_ws_pong` -> sends `{"type": "pong"}` else `_send_vision_generation_item(...)`; drains `while not queue.empty()`; checks `vision.refresh_status()`, computes `status_payload` and sends `vision_status` **ONLY if `status_payload != last_status`** (updating `last_status = status_payload`).
         - Run `done, pending = await asyncio.wait([sender_task, receiver_task], return_when=asyncio.FIRST_COMPLETED)`, cancel pending tasks, inspect task exceptions so unexpected errors (not `WebSocketDisconnect` / `CancelledError`) are still logged (`log.exception` / `log.debug`), and clean up `app.state.vision_ws_clients.pop(websocket, None)` in `finally`.
  2. Frontend (`useVisionSync.ts`, `VisionContext.tsx`, `GeometryContext.tsx`, `GoBoardSvg.tsx`, `BaipuSessionPage.tsx`):
     - `useVisionSync.ts`: handle `msg?.type === 'pong' || msg?.type === 'vision_status'` cleanly without appending to `syncEvents` or changing `latestEvent` / `syncEvents` identity!
     - `VisionContext.tsx` & `GeometryContext.tsx`: implement small structural `deepEqual` helper for `visionStatusEqual` and `geometryStatusEqual` (covering nested `progress` & `metrics` on `GeometryStatus`), guard error-branch updaters so identical null-capability states preserve `previous` reference, and memoize callbacks + Context `value` with `useCallback` / `useMemo`.
     - `GoBoardSvg.tsx`: wrap with `React.memo(GoBoardSvgImpl, areGoBoardPropsEqual)` comparing ALL real `GoBoardSvgProps` (`size`, `last`, `ghostFor`, `muted`, `label`, `black`, `white`, `ghost`, `atari`, `remove`, `hint`, `highlights`, `pending`, `window`, `numbers`, `letters`, `shapes`), using O(1) `===` fast path followed by shallow/record equality.
     - `BaipuSessionPage.tsx:770`: memoize `pending` (`useMemo(() => ghost[0] && nextColor ? { at: ghost[0], color: nextColor } : undefined, [ghost, nextColor])`).

- [ ] **Step 4: Run tests & Black formatting check (Green check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m pytest tests/test_vision_pump.py tests/web_ui/test_board_lifespan_camera_degraded.py tests/test_ws_json_safe.py tests/test_ws_route_order.py tests/web_ui/test_vision_api.py -v && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m black --check -l 120 katrain/web/server.py katrain/vision/service.py katrain/vision/worker_inprocess.py tests/test_vision_pump.py && cd katrain/web/ui && npx vitest run src/kiosk/hooks/useVisionSync.test.ts src/kiosk/hooks/useVisionSync.test.tsx src/kiosk/context/VisionContext.test.tsx src/kiosk/context/GeometryContext.test.tsx src/kiosk/shell/GoBoardSvg.test.tsx src/kiosk/__tests__/BaipuSessionPage.test.tsx
  ```
  Expected: ALL PASS.

- [ ] **Step 5: Commit Task 2 cleanly**
  `git commit` Task 2 changes on `feat/board-sound-led-sync`.

---

### Task 4: Atomic Baipu/Report Monitor Step, Parallel LED Sync, Blink Queue Serialization, Monitor `illegal_change` Suppression, and Backlit Stone Unfreeze (Wave 3 Parallel)

**Files:**
- Modify: `katrain/vision/models/vision_profiles.json`
- Modify: `katrain/vision/model_profiles.py` (`_BUILTIN_PROFILES` parity with `vision_profiles.json`)
- Modify: `katrain/vision/sync.py`
- Modify: `katrain/vision/service.py`
- Modify: `katrain/vision/worker_inprocess.py`
- Modify: `katrain/vision/worker.py`
- Modify: `katrain/web/api/v1/endpoints/vision.py`
- Modify: `tests/test_vision/test_model_profiles.py` & `tests/test_vision/test_worker_safety.py`
- Modify: `tests/test_vision/test_sync_regressions.py` & `tests/test_vision/test_worker_commands.py`
- Modify: `tests/web_ui/test_vision_api.py` (or `tests/test_vision_api.py`)
- Modify: `katrain/web/ui/src/api.ts`
- Modify: `katrain/web/ui/src/kiosk/hooks/physicalBaipuMachine.ts` & `physicalBaipuMachine.test.ts`
- Modify: `katrain/web/ui/src/kiosk/hooks/usePhysicalBaipu.ts` & `usePhysicalBaipu.test.tsx`
- Modify: `katrain/web/ui/src/kiosk/pages/ReportDetailPage.test.tsx` & `katrain/web/ui/src/kiosk/pages/KifuReportDetailPage.test.tsx`

- [ ] **Step 1: Write failing backend & frontend tests**
  1. Backend `repvgg_grid19` profile & worker config (`tests/test_vision/test_model_profiles.py`, `tests/test_vision/test_worker_safety.py`):
     - Update/verify `repvgg_grid19` calibrated params in `test_model_profiles.py` (`lines 39-44, 151-156, 204-208, 214-215, 281-285, 305`) and `test_worker_safety.py` (`line 1923`) to:
       `confidence_threshold = 0.50`, `confidence_keep = 0.35`, `confidence_sustain = 0.20`, `ambiguous_confidence = 0.60`, `move_confirm_fast_confidence = 0.80` (keeping `move_confirm_fast_frames = 2`, `move_confirm_frames = 4`, `frame_average = 1`, `enhance = "off"`).
     - Ensure `test_resolve_vision_profile_overrides_and_non_profile_keys` & block `# 3)` (`lines 219-233`) assert explicit overrides that genuinely differ from `repvgg_grid19` (e.g. `ambiguous_confidence=0.65`, `move_confirm_fast_confidence=0.70`, `confidence_threshold=0.42`, `move_confirm_fast_frames=3`, `confidence_keep=None`) so override precedence isn't vacuous when `0.50` equals default `0.5`.
  2. Backend sync & worker (`tests/test_vision/test_sync_regressions.py` + `tests/test_vision/test_worker_commands.py`):
     - When `worker._monitor_mode` is True (`not self._game_active`) and `MoveDetector` confirms a stone `(r, c, color)` via `witness_ok`:
       1. `move_confirmed` event is emitted ONCE.
       2. Same-frame AND subsequent frames BEFORE `set_expected_board` / `enter_setup_mode` arrives do **NOT** emit `illegal_change` for `(r, c, color)`.
       3. `worker._sync.has_confirmed_move` REMAINS `False` (`test_monitor_confirmation_remains_a_dict_without_single_point_ownership` passes unchanged) AND `diff_count` stays unmasked (`sync.py:651` untouched).
       4. Removing that stone on a subsequent frame, replacing its color, or calling `set_expected_board` / `enter_setup_mode` / `reset` clears `_monitor_accepted[(r, c)]` so real removals/mismatches are properly detected.
       5. Verify parity for both `InProcessVisionWorker` (`worker_inprocess.py`) and subprocess `VisionWorker` (`worker.py`).
  3. Backend API (`tests/web_ui/test_vision_api.py` / `tests/test_vision_api.py`):
     - Test `POST /api/v1/vision/monitor-step`:
       - Accepts `armed`, `expected_board`, `setup_target`, `setup_id`, `monitor`, `paused`.
       - When `{armed: true, expected_board: B}` is sent, calls `set_move_armed(False)` -> `set_expected_board(B)` -> `set_move_armed(True)` in safe deterministic order in one HTTP call.
       - Rejects `expected_board` with `409` if `vision.bound_session_id` is set, and rejects invalid shapes (`!= 19x19`) with `422`.
  4. Frontend (`physicalBaipuMachine.test.ts`, `usePhysicalBaipu.test.tsx`, `ReportDetailPage.test.tsx`, `KifuReportDetailPage.test.tsx`):
     - `finish(s)` emits `[{ kind: 'matched' }]` cleanly (eliminating the `armMoves(false) -> OFF -> matched()` pre-render delay & dark flicker!), while keeping `awaitPlacement`'s `['armMoves', 'expectedBoard', 'armMoves', 'leds']` command array intact in `physicalBaipuMachine.ts` so `physicalBaipuMachine.test.ts:20` passes!
     - `AMBIGUOUS_STONE` (mapped from `/ws/vision` `'ambiguous_stone'` event) when `s.phase === 'await' && samePoint(s.next, row, col)` emits `[OFF, { kind: 'relightLater', ms: 3000 }]` (identically to `MOVE_PENDING`) so glare under a translucent White stone clears immediately and re-lights after 3000ms if confirmation doesn't follow; when `(row, col) !== s.next` or `phase !== 'await'`, returns `none(s)`.
     - In `usePhysicalBaipu.ts`, when coalescing `[armMoves(false), expectedBoard, armMoves(true), leds]` with `API.visionMonitorStep` present:
       - `onMatched` fires cleanly in `enqueue`, AND the follow-up `awaitPlacement` executes `API.visionMonitorStep({ armed: true, expected_board })` **in parallel** (`Promise.all`) with `setLeds(ledsCmd.steady, ledsCmd.blink)` (delegated to `enqueueLed`), without intermediate `LedAPI.clear()` and without redundant `visionMoveDetection(false)`!
       - Verify `setup()` STILL awaits `setLeds(cmd.steady, cmd.blink)` (`LedAPI.clear()`) **before** calling `API.visionSetupMode(...)` (`usePhysicalBaipu.test.tsx:42-52`).
       - Verify legacy fallback when `API.visionMonitorStep` is missing in mocks (`usePhysicalBaipu.test.tsx:12-17`).
       - Blink race test: with a slow/deferred `LedAPI.points` / `LedAPI.clear` during `BLINK_MS` (`450ms`), trigger `OFF` / next step -> verify stale blink tick NEVER runs or overtakes later LED commands (`ledTailRef` + `ledGenRef` serialization, while `AMBIGUOUS_STONE` -> `OFF` still clears `lastLedKey` cleanly so `RELIGHT` restores `s.next`!).

- [ ] **Step 2: Run failing tests (Red check)**
  Run backend `test_model_profiles.py` / sync / worker / API tests + frontend `usePhysicalBaipu.test.tsx` / `physicalBaipuMachine.test.ts`. Expected: New assertions FAIL.

- [ ] **Step 3: Implement profile recalibration, backend atomic monitor-step + monitor `illegal_change` suppression, and frontend coalescing + blink serialization + `ambiguous_stone` handling**
  1. `katrain/vision/models/vision_profiles.json` & `katrain/vision/model_profiles.py`:
     - Update `repvgg_grid19.params` identically in both disk JSON and `_BUILTIN_PROFILES`:
       `confidence_threshold: 0.50`, `confidence_keep: 0.35`, `confidence_sustain: 0.20`, `ambiguous_confidence: 0.60`, `move_confirm_fast_confidence: 0.80` (keeping `move_confirm_fast_frames: 2`, `move_confirm_frames: 4`, `frame_average: 1`, `enhance: "off"`).
  2. `katrain/vision/sync.py`:
     - Add `self._monitor_accepted: dict[tuple[int, int], int] = {}` initialized in `__init__`, cleared in `reset()`, `set_expected_board()`, and `enter_setup_mode()`.
     - Add `accept_monitor_move(self, row: int, col: int, color: int) -> None` (touches ONLY `_monitor_accepted` — NEVER sets `self._confirmed_move`, NEVER touches `self.is_bound` because no `is_bound` attribute exists!).
     - In `_compare_boards`: do NOT mask `diff_count` (`sync.py:651` untouched); when identifying mismatch/extra points for `ILLEGAL_CHANGE`, prune `(r, c)` from `_monitor_accepted` if `int(self._expected_board[r, c]) != EMPTY or int(observed_board[r, c]) != accepted_color`, and skip `(r, c)` from mismatch/illegal reporting when `_monitor_accepted.get((r, c)) == int(observed_board[r, c])`.
  3. `katrain/vision/worker_inprocess.py` (`2397`) & `katrain/vision/worker.py` (`683`):
     - On `witness_ok` in `if not self._game_active:` monitor branch: set `claimed_this_frame = (int(row), int(col), int(color))` AND call `accept_fn = getattr(self._sync, "accept_monitor_move", None); if callable(accept_fn): accept_fn(int(row), int(col), int(color))`.
  4. `katrain/vision/service.py` & `katrain/web/api/v1/endpoints/vision.py`:
     - Add `apply_monitor_step(self, *, monitor: bool | None = None, paused: bool | None = None, armed: bool | None = None, expected_board: np.ndarray | None = None, setup_target: np.ndarray | None = None, setup_id: str | None = None)` on `VisionService` executing `monitor` -> `paused` -> disarm (`set_move_armed(False)` whenever `armed is False` OR updating `expected_board` while `armed is True`) -> `setup_target` / `expected_board` -> `set_move_armed(True)` (if `armed is True`).
     - Add `MonitorStepRequest` (validating 19x19 shapes cleanly) and `@router.post("/monitor-step")` in `vision.py` (enforcing 409 when `bound_session_id` is set and `expected_board` is provided).
  5. `katrain/web/ui/src/api.ts` & test mocks:
     - Add `API.visionMonitorStep(payload: { monitor?: boolean; paused?: boolean; armed?: boolean; expected_board?: number[][]; setup_target?: number[][]; setup_id?: string }): Promise<void>`.
     - Add `visionMonitorStep` to `hardwareMocks` in `ReportDetailPage.test.tsx:26` + API spread, and `mocks` in `KifuReportDetailPage.test.tsx:13` + API spread so `...actual.API` never hits live `fetch()`.
  6. `katrain/web/ui/src/kiosk/hooks/physicalBaipuMachine.ts` & `usePhysicalBaipu.ts`:
     - Change `finish(s)` (`physicalBaipuMachine.ts:64-67`) to `[{ kind: 'matched' }]` (keep `awaitPlacement` `['armMoves', 'expectedBoard', 'armMoves', 'leds']` intact; update any `physicalBaipuMachine.test.ts` test asserting `finish`'s old 3 commands).
     - Add explicit helper `samePoint = (p: Point | undefined, row: number, col: number) => !!p && p.row === row && p.col === col` (intentionally ignoring `color`, unlike `isNext`) and `{ type: 'AMBIGUOUS_STONE'; row: number; col: number }` in `physicalBaipuMachine.ts` sharing the `MOVE_PENDING` glare-clear branch (`s.phase === 'await' && samePoint(s.next, e.row, e.col) ? { state: s, commands: [OFF, { kind: 'relightLater', ms: 3000 }] } : none(s)`), and dispatch `AMBIGUOUS_STONE` on `'ambiguous_stone'` events in `usePhysicalBaipu.ts`.
     - Implement serialized `ledTailRef` (`enqueueLed`) + intra-turn `ledGenRef` inside `usePhysicalBaipu.ts`:
       - Have `setLeds(steady, blink)` update `steadyRef` / `blinkRef` / `blinkOn` cleanly and delegate through `renderLeds()` -> `enqueueLed(ledGen, fn)`, moving the `key === lastLedKey.current` check, `lastLedKey.current = key` update, and `setLedOk(r.connected)` / `catch(() => setLedOk(false))` **inside** the serialized callback (checking `gen === genRef.current && activeRef.current && ledGen === ledGenRef.current` before sending so stale blink ticks or aborted commands never poison `lastLedKey` or overwrite newer LEDs!).
       - Coalesce `[armMoves(false), expectedBoard, armMoves(true), leds]` inside `enqueue` when `typeof API.visionMonitorStep === 'function'` via `await Promise.all([API.visionMonitorStep({ armed: true, expected_board }), setLeds(ledsCmd.steady, ledsCmd.blink)])` — always calling `setLeds` (never bypassing `steadyRef`/`blinkRef`/`lastLedKey`)! Keep sequential fallback when `API.visionMonitorStep` is omitted!
       - Make `run({ kind: 'leds' })` return/await `setLeds(cmd.steady, cmd.blink)` (so `setup()` clears LEDs and updates `lastLedKey` before calling `visionSetupMode`).
       - Route ALL `BLINK_MS` interval ticks through `renderLeds` (`ledGenRef` incremented per `setLeds` / cleanup so intra-turn transitions abort queued blink ticks!).
       - For unmount cleanup (`activeRef.current = false; genRef.current += 1; ledGenRef.current += 1`), capture `cleanupLedGen = ledGenRef.current` **after** incrementing and enqueue cleanup `LedAPI.clear()` directly onto `ledTailRef` gating only on `ledGenRef.current === cleanupLedGen` (NOT on `activeRef`!) so unmount clear always runs unless a new mount takes over.

- [ ] **Step 4: Run tests & Black formatting check (Green check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m pytest tests/test_vision/ tests/test_vision_api.py tests/web_ui/test_vision_api.py -v && /Users/fan/Repositories/katrain-kiosk-debug/.venv/bin/python -m black --check -l 120 katrain/vision/model_profiles.py katrain/vision/sync.py katrain/vision/service.py katrain/vision/worker_inprocess.py katrain/vision/worker.py katrain/web/api/v1/endpoints/vision.py tests/test_vision/ && PYTHONPATH=/Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync:/Users/fan/Repositories/smartbox-software /opt/miniconda3/envs/py311_smartbox/bin/python -m pytest /Users/fan/Repositories/smartbox-software/gomoku/api/tests/test_vision_katrain_contract.py -v && cd katrain/web/ui && npx vitest run src/kiosk/hooks/physicalBaipuMachine.test.ts src/kiosk/hooks/usePhysicalBaipu.test.tsx src/kiosk/hooks/useReportPhysicalBoard.test.tsx src/kiosk/pages/ReportDetailPage.test.tsx src/kiosk/pages/KifuReportDetailPage.test.tsx
  ```
  Expected: ALL PASS.

- [ ] **Step 5: Commit Task 4 cleanly**
  `git commit` Task 4 changes on `feat/board-sound-led-sync`.

---

### Task 6: Tsumego Direct Removing/Replying LED Sync & Flash Serialization (Wave 3 Parallel)

**Files:**
- Modify: `katrain/web/ui/src/kiosk/hooks/physicalTsumegoMachine.ts`
- Modify: `katrain/web/ui/src/kiosk/hooks/physicalTsumegoMachine.test.ts`
- Modify: `katrain/web/ui/src/kiosk/hooks/usePhysicalTsumego.ts`
- Modify: `katrain/web/ui/src/kiosk/hooks/usePhysicalTsumego.test.tsx`

- [ ] **Step 1: Write failing tests for immediate removing/replying LEDs & flash interval serialization**
  1. In `physicalTsumegoMachine.test.ts`:
     - On `MOVE_APPLIED` (`incorrect`) with physical wrong point (`wrongPoint?: [number, number]`), assert commands include `ledPoints` highlighting `{ row, col, color: 'flash' }` **immediately** alongside `['armMoves', 'speak', 'setupMode', 'ledPoints']` (while keeping screen-click wrong moves safe without bogus physical flash when no `wrongPoint` exists on physical board).
     - On `BOARD_SETTLED` during `replying` when `pendingReply` was recorded (`{ player, coords: [x, y] }`), derive `boardSize = event.board.length` (note `MachineState` has NO `boardSize` field!) with bounds check `0 <= x < boardSize && 0 <= y < boardSize`, and assert commands include `ledPoints` highlighting `{ row: boardSize - 1 - y, col: x, color: player === 'B' ? 'black' : 'white' }` **immediately** alongside `'setupMode'`!
     - Update the exact-order assertions in `physicalTsumegoMachine.test.ts` (`lines 302, 354`) intentionally when `wrongPoint` / `pendingReply` emits `ledPoints`.
  2. In `usePhysicalTsumego.test.tsx`:
     - Verify `MOVE_CONFIRMED` wrong move and `BOARD_SETTLED` AI reply trigger `LedAPI.points` **immediately** before any `setup_progress` event arrives.
     - Verify unified LED queue (`ledQueueRef` + `ledInFlightRef` + `ledGenRef`) runs `fn()` **synchronously when idle** (0 extra microtasks, preserving the single-`Promise.resolve()` microtask flushes in `usePhysicalTsumego.test.tsx:154, 437-445`!) and serializes delayed in-flight `LedAPI.points` from the `450ms` flash interval behind/against `LedAPI.clear()` and new `LedAPI.points()` using `ledGenRef` (skipping stale flash ticks superseded even within the same `runId`, e.g. `removing -> ready`).

- [ ] **Step 2: Run failing tests (Red check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync/katrain/web/ui && npx vitest run src/kiosk/hooks/physicalTsumegoMachine.test.ts src/kiosk/hooks/usePhysicalTsumego.test.tsx
  ```
  Expected: FAIL on new direct LED & serialization assertions.

- [ ] **Step 3: Implement direct LED emission & unified LED queue in Tsumego**
  1. `physicalTsumegoMachine.ts`:
     - Add optional `wrongPoint?: [number, number]` (vision coords `[row, col]`) to `MOVE_APPLIED` event; pass `wrongPoint: [evt.row, evt.col]` when triggered physically from `MOVE_CONFIRMED` in `usePhysicalTsumego.ts`.
     - On `MOVE_APPLIED` (`incorrect`) when `wrongPoint` is set, emit `{ kind: 'ledPoints', points: [{ row, col, color: 'flash' }] }` immediately in addition to `['armMoves(false)', 'speak("wrong_remove")', 'setupMode(preBoard)']` (`usePhysicalTsumego.ts:139-149` already derives `flashPtsRef`/`flashOnRef` and starts the `450ms` flash interval directly from `'flash'` points, requiring no extra `flashTargets` field on `MachineState`).
     - On `BOARD_SETTLED` during `replying` when `state.pendingReply` is set: compute `boardSize = event.board.length`; check `0 <= x < boardSize && 0 <= y < boardSize`; convert `[x, y]` to `row = boardSize - 1 - y, col = x`; emit `{ kind: 'ledPoints', points: [{ row, col, color: pendingReply.player === 'B' ? 'black' : 'white' }] }` alongside `{ kind: 'setupMode', board: event.board }` (and subsequent `SETUP_PROGRESS` continues reconciling any multi-stone/capture diffs seamlessly).
  2. `usePhysicalTsumego.ts`:
     - Implement unified `enqueueLed(runId, ledGen, fn)` queue using `ledInFlightRef` + `ledChainRef` + `ledGenRef` (bumped on every `ledPoints` / `ledClear` / run teardown):
       - Move `lastLedKeyRef` equality check & update **inside** the serialized `enqueueLed` callback so aborted/superseded ticks never corrupt `lastLedKeyRef`.
       - When `ledInFlightRef.current === 0`, invoke `fn()` **synchronously on the exact call turn** (`0` extra microtask wrappers) and settle `ledInFlightRef` via a single `.then(done, done)` continuation so 1-microtask interval/unmount tests (`usePhysicalTsumego.test.tsx:154, 437-445`) remain exact!
       - When `ledInFlightRef.current > 0`, chain behind `ledChainRef.current`, skipping execution if `runIdRef.current !== runId || ledGenRef.current !== ledGen` (cleanup `LedAPI.clear()` captures `cleanupLedGen = ledGenRef.current` after bumping and checks only `ledGenRef.current === cleanupLedGen`).
     - Route ALL `LedAPI.points`, `LedAPI.clear`, and `450ms` flash interval ticks through `enqueueLed`.

- [ ] **Step 4: Run tests (Green check)**
  Run:
  ```bash
  cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-board-sound-led-sync/katrain/web/ui && npx vitest run src/kiosk/hooks/physicalTsumegoMachine.test.ts src/kiosk/hooks/usePhysicalTsumego.test.tsx src/kiosk/__tests__/TsumegoProblemPage.test.tsx
  ```
  Expected: ALL PASS.

- [ ] **Step 5: Commit Task 6 cleanly**
  `git commit` Task 6 changes on `feat/board-sound-led-sync`.

---

## Final Whole-Branch Verification Gate

After all 6 tasks pass Pro Final Code Review:
1. `black --check -l 120` on all modified Python files.
2. Frontend:
   ```bash
   cd katrain/web/ui && npm test -- --run && npm run build && npm run build:smartbox-kiosk-2d
   ```
3. Backend (`py311_smartbox` & `.venv`):
   ```bash
   pytest tests/test_vision/ tests/test_vision_move_poller.py tests/test_physical_move_safety_acceptance.py tests/test_vision_api.py tests/test_vision_pump.py tests/test_geometry_api.py tests/test_physical_play*.py tests/web_ui/ tests/test_ws_json_safe.py tests/test_ws_route_order.py
   ```
4. Cross-repo contract test against worktree `PYTHONPATH`:
   ```bash
   PYTHONPATH=<WORKTREE>:/Users/fan/Repositories/smartbox-software /opt/miniconda3/envs/py311_smartbox/bin/python -m pytest /Users/fan/Repositories/smartbox-software/gomoku/api/tests/test_vision_katrain_contract.py -v
   ```
5. 4-step cloud deploy (`feat/board-sound-led-sync` -> `develop` -> `smartbox-software/vendor/katrain` -> `home-ubuntu` & `ucloud-v100`) + local ARM64 `katrain.so` compilation via `python3 scripts/build_rk3562_katrain_so.py --ref <published-develop-sha> --output /tmp/rk3562-katrain-build/<short-sha>/katrain.so` (STOP before pushing/restarting `rk3562-v2-local`!).
