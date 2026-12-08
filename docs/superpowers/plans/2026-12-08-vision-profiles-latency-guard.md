# Vision Profiles, Fast Confirmation & Physical Guard Race Fix Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Cut RK3562 `repvgg_grid19` recognition/submission latency via per-model vision profiles (`frame_average=1`, `enhance="off"`, `move_confirm_fast_frames=2`, `move_confirm_frames=4`, calibrated thresholds, poller `0.02s`), eliminate the `observation_unusable` hand-motion race in `_validate_physical_submission`, and align `smartbox-software` systemd provisioning.

**Architecture:** Introduce `katrain/vision/models/vision_profiles.json` plus a Nuitka-safe loader `katrain/vision/model_profiles.py` wired into `VisionServiceConfig` (`katrain/vision/config_service.py`) and `katrain/web/server.py` with `explicit CLI/kwarg > matched model profile > "default"` precedence. Bypass `FrameAverager` blending and all redundant unaveraged second NPU passes (including all 4 `_witness_reference` callsites) when `frame_average <= 1` in both `worker_inprocess.py` and `worker.py`, propagate exact `frame_unusable_reason` through `WorkerStatus`, immediate usability-transition publishes in `worker.py`, and `VisionService.get_board_observation_details()` so `_validate_physical_submission` skips `observation_unusable` strictly on same-sequence `"motion"` races while keeping all security checks fail-closed, and remove legacy YOLO threshold overrides from `smartbox-katrain.service.d/20-vision-led.conf`.

**Tech Stack:** Python 3.11, dataclasses, FastAPI, NumPy, OpenCV, pytest, Nuitka (`scripts/build_rk3562_katrain_so.py`), systemd provisioning (`smartbox-software`).

**Spec:** Task requirements in prompt (Changes 1–4 + `smartbox-software` provisioning alignment).

## Global Constraints

- **Isolated Worktree Only:** All KaTrain edits happen inside `/Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-vision-profiles-fast-confirm-guard` (`feat/vision-profiles-fast-confirm-guard`). Never modify `/Users/fan/Repositories/katrain-kiosk-debug` or `/Users/fan/Repositories/katrain`.
- **Gomoku Isolation:** Never modify or overwrite `go4_s.rknn`, `go4_s.meta.json`, or `smartbox-gomoku.service.d/20-vision-led.conf`; `"default"` profile MUST preserve 100% backward compatibility with legacy YOLO/Gomoku (`confidence_threshold=0.5`, `confidence_keep=None`, `confidence_sustain=None`, `ambiguous_confidence=0.65`, `move_confirm_fast_confidence=0.70`, `move_confirm_fast_frames=3`, `move_confirm_frames=5`, `frame_average=8`, `enhance="clahe"`).
- **`"repvgg_grid19"` Profile Values (exact):** `confidence_threshold=0.65`, `confidence_keep=0.45`, `confidence_sustain=0.25`, `ambiguous_confidence=0.75`, `move_confirm_fast_confidence=0.85`, `move_confirm_fast_frames=2`, `move_confirm_frames=4`, `frame_average=1`, `enhance="off"`.
- **Precedence:** `explicit CLI flags / constructor overrides > matched model profile > "default" profile`. Unset CLI flags (`None`) must never stomp matched profile values.
- **Fail-Closed Security Guard:** `_validate_physical_submission` skips `observation_unusable` (`not frame_usable`) ONLY when `details is not None and (not frame_usable) and frame_unusable_reason == "motion" and move_seq > 0 and observed_seq == move_seq and details.get("sync_state") not in ("board_lost", "degraded")`, while keeping `observed_raw is not None`, `stone_missing`, `wrong_color`, `validate_physical_parent_board`, and all real failure reasons (`"board_lost"`, `"camera_dropout"`, `"exposure"`, `"paused"`, `"degraded"`, `"hint_gate"`, `"idle"`, `"usb_recovery"`, `""`) strictly fail-closed.
- **Nuitka `.so` Packaging Safety:** `scripts/build_rk3562_katrain_so.py` compiles only `.py` modules into a single `katrain.so` binary (`deploy-katrain-so-to-rk3562.sh` copies only `katrain.so`). `model_profiles.py` must fall back cleanly to a parity-tested built-in dict when `VISION_PROFILES_PATH` is absent on disk inside `katrain.so`.
- **No `rk3562-v2-local` Interference:** Never deploy to or restart `rk3562-v2-local` during this session. Preserve any unrelated dirty files in `smartbox-software`.
- **Formatting:** Python changes must pass `black --check -l 120`.

## Review Focus

1. **Single-file Nuitka `katrain.so` without `vision_profiles.json` on disk:** `load_vision_profiles()` falls back to `copy.deepcopy(_BUILTIN_PROFILES)` only when `VISION_PROFILES_PATH` does not exist on disk; a corrupt JSON file on disk raises loudly rather than silently falling back (tested in Task 1).
2. **Explicit override matching default value on a non-default model:** Passing `confidence_threshold=0.5`, `move_confirm_fast_frames=3`, or `confidence_keep=None` explicitly to `VisionServiceConfig(model_path="repvgg_grid19_320_kl.rknn", ...)` must preserve the explicit override rather than letting `"repvgg_grid19"` overwrite it (tested in Task 1).
3. **Corrupt or missing model sidecar JSON on disk:** When a model file exists on disk with a malformed `.meta.json`/`.json` sidecar, `match_vision_profile()` logs a warning and falls back to filename stem matching / `"default"` without crashing server startup (tested in Task 1).
4. **Non-motion failure preserved across subsequent motion frame on same `observation_seq` (without trapping transient pauses):** When frame `k` confirms a move, frame `k+1` hits a sticky physical failure (`"board_lost"`, `"degraded"`, `"exposure"`, or `"camera_dropout"`) leaving `_last_published_board`/`_last_detected_board` cleared and `observation_seq == k`, and frame `k+2` hits motion (`not still`), `frame_unusable_reason` MUST retain the sticky physical failure reason rather than downgrading to `"motion"`; meanwhile, `"paused"` preserves live `detected_board` (for `PhysicalPlayOrchestrator._tick_awaiting_removal()`) and once `"paused"` / `"hint_gate"` / `"idle"` clears, motion reports `"motion"` normally (tested in Task 3).
5. **Motion race bypass never weakens downstream validation:** Under `frame_usable=False`, `frame_unusable_reason="motion"`, and `observed_seq == move_seq > 0`, `_validate_physical_submission` must still reject `stone_missing`, `wrong_color`, invalid parent board, `observed_seq > move_seq`, `move_seq == 0`, `observed_raw=None`, and `sync_state="board_lost"` (tested in Task 4).

---

### Task 1: Per-Model Vision Profile Config & CLI Integration

**Files:**
- Create: `katrain/vision/models/vision_profiles.json`
- Create: `katrain/vision/model_profiles.py`
- Modify: `katrain/vision/config_service.py:1-127`
- Modify: `katrain/web/server.py:6890-6906,7018-7033`
- Modify: `spec/KaTrain.spec:43-54`
- Create: `tests/test_vision/test_model_profiles.py`
- Modify: `tests/test_vision/test_config_service.py:1-20`

**Interfaces:**
- Produces in `katrain/vision/model_profiles.py`:
  - `PROFILE_FIELDS: tuple[str, ...]`
  - `VISION_PROFILES_PATH: Path`
  - `load_vision_profiles(profiles_path: str | Path | None = None) -> dict[str, Any]`
  - `read_model_sidecar(model_path: str | Path) -> dict[str, Any]`
  - `match_vision_profile(model_path: str | Path = "", *, meta: dict[str, Any] | None = None, profiles_data: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]`
  - `resolve_vision_profile(model_path: str | Path = "", overrides: dict[str, Any] | None = None, *, meta: dict[str, Any] | None = None, profiles_path: str | Path | None = None) -> tuple[str, dict[str, Any]]`
- Produces in `katrain/vision/config_service.py`:
  - `resolve_profile(model_path: str = "", **overrides: Any) -> tuple[str, dict[str, Any]]`
  - `VisionServiceConfig` with automatic profile resolution in wrapped `__init__` preserving exact `explicit` args (tracked via `inspect.signature(_dataclass_init).bind(...)`), `resolved_profile` property, `apply_profile(...)`, and `to_worker_config() -> dict` returning all existing keys unchanged. Note: `server.py:run_web()` resolves the profile on `VisionServiceConfig(**vision_kwargs)` BEFORE `attach_parallax()` runs `dataclasses.replace(vision_config, parallax=...)` (since `dataclasses.replace` forwards all `init=True` fields explicitly, preserving the already-resolved values).
- Produces in `katrain/web/server.py`:
  - `--vision-move-fast-frames` CLI option (`type=int, default=None`) wired into `vision_kwargs["move_confirm_fast_frames"]` only when `is not None`.

- [ ] **Step 1: Write failing tests in `tests/test_vision/test_model_profiles.py` and `tests/test_vision/test_config_service.py`**

```python
# tests/test_vision/test_model_profiles.py
def test_builtin_profiles_match_json_file():
    from katrain.vision.model_profiles import _BUILTIN_PROFILES, VISION_PROFILES_PATH, load_vision_profiles
    assert json.loads(VISION_PROFILES_PATH.read_text(encoding="utf-8")) == _BUILTIN_PROFILES
    assert load_vision_profiles() == _BUILTIN_PROFILES

def test_missing_default_json_uses_deepcopy_builtin_but_corrupt_raises(tmp_path, monkeypatch):
    import katrain.vision.model_profiles as mp
    monkeypatch.setattr(mp, "VISION_PROFILES_PATH", tmp_path / "absent.json")
    loaded = mp.load_vision_profiles()
    assert loaded == mp._BUILTIN_PROFILES
    loaded["default"]["confidence_threshold"] = 0.99
    assert mp._BUILTIN_PROFILES["default"]["confidence_threshold"] == 0.5
    bad = tmp_path / "bad.json"
    bad.write_text("{invalid", encoding="utf-8")
    monkeypatch.setattr(mp, "VISION_PROFILES_PATH", bad)
    with pytest.raises(ValueError):
        mp.load_vision_profiles()

@pytest.mark.parametrize("model_path,meta,expected_name", [
    ("", None, "default"),
    ("go4_s.rknn", {"format": "rknn_split", "source": "go4_s_best"}, "default"),
    ("/opt/smartbox/share/katrain-vision/repvgg_grid19_320_kl.rknn", None, "repvgg_grid19"),
    ("custom_model.rknn", {"source": "go5_19g_repvgg_grid19_320"}, "repvgg_grid19"),
    ("custom_model.rknn", {"format": "rknn_grid19"}, "repvgg_grid19"),
    ("custom_model.onnx", {"format": "onnx_grid19"}, "repvgg_grid19"),
    ("custom_model.rknn", {"format": "grid19"}, "repvgg_grid19"),
    ("custom_model.rknn", {"arch": "repvgg_grid19"}, "repvgg_grid19"),
    ("repvgg_grid19_320_kl.rknn", {"profile": "default"}, "default"),
])
def test_match_vision_profile_metadata_and_stem_and_fallback(model_path, meta, expected_name):
    name, _ = match_vision_profile(model_path, meta=meta)
    assert name == expected_name

def test_sidecar_discovery_handles_meta_json_json_and_corrupt_sidecar(tmp_path):
    # Checks .meta.json, fallback .json (e.g. repvgg_grid19_320_kl.json), and corrupt sidecar resilience
    ...

def test_vision_service_config_profile_precedence_and_cli_integration(monkeypatch):
    # 1) Default / go4_s.rknn preserves legacy defaults: move_confirm_frames=5, fast_frames=3,
    #    fast_confidence=0.70, frame_average=8, enhance="clahe", confidence_threshold=0.5, ambiguous_confidence=0.65
    # 2) repvgg_grid19_320_kl.rknn gets exact calibrated values without CLI overrides
    # 3) Explicit overrides matching default literals (confidence_threshold=0.5, move_confirm_fast_frames=3,
    #    confidence_keep=None) win over matched repvgg_grid19 profile
    # 4) server.build_parser() / server.run_web() with --vision-model .../repvgg_grid19_320_kl.rknn and
    #    unset optional flags applies repvgg_grid19, while --vision-move-fast-frames 3 overrides only fast frames
    ...
```

Also extend `tests/test_vision/test_config_service.py` to test `resolve_profile` and `VisionServiceConfig(model_path=".../repvgg_grid19_320_kl.rknn")` vs `VisionServiceConfig(model_path=".../go4_s.rknn")`.

- [ ] **Step 2: Run tests to verify RED**

Run: `KATRAIN_DATABASE_URL=sqlite:///:memory: /opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q tests/test_vision/test_model_profiles.py tests/test_vision/test_config_service.py`
Expected: FAIL with `ModuleNotFoundError: No module named 'katrain.vision.model_profiles'`.

- [ ] **Step 3: Create `katrain/vision/models/vision_profiles.json` and `katrain/vision/model_profiles.py`**

`vision_profiles.json` contains `"default"` and `"profiles.repvgg_grid19"` with `match`:
- `"profiles": ["repvgg_grid19"]`
- `"formats": ["rknn_grid19", "onnx_grid19", "grid19"]`
- `"archs": ["repvgg_grid19"]`
- `"sources": ["repvgg_grid19"]`
- `"stems": ["repvgg_grid19"]`
and exact `params` from Global Constraints.

`model_profiles.py` implements:
- `_BUILTIN_PROFILES` matching `vision_profiles.json` verbatim.
- `load_vision_profiles(profiles_path=None)`: reads `profiles_path` if given (raising on missing/invalid); otherwise reads `VISION_PROFILES_PATH` if `is_file()`, returning `copy.deepcopy(_BUILTIN_PROFILES)` only when `VISION_PROFILES_PATH` is absent on disk (single-file Nuitka `.so` runtime). Validates top-level dict schema (`default` dict + `profiles` dict).
- `read_model_sidecar(model_path)`: tries `{model}.meta.json` then `{model}.json` (`with_suffix(...)`); returns parsed dict or `{}` (logs warning on invalid JSON/read error).
- `match_vision_profile(model_path="", *, meta=None, profiles_data=None)`: checks `meta["profile"]` first (exact case-insensitive match against `"default"` or named profiles), then for each profile checks `meta["format"]` (`formats` exact match), `meta["arch"]` (`archs` exact/substring match), `meta["source"]` (`sources` case-insensitive substring match, e.g. `"go5_19g_repvgg_grid19_320"` matches `"repvgg_grid19"`), then `Path(model_path).stem` (`stems` case-insensitive substring match); falls back to `"default"`.
- `resolve_vision_profile(...)`: merges `default` params + matched profile params + explicit `overrides` (only for keys in `PROFILE_FIELDS` present in `overrides`).

- [ ] **Step 4: Wire `katrain/vision/config_service.py`, `katrain/web/server.py`, and `spec/KaTrain.spec`**

- In `katrain/vision/config_service.py`:
  - Import `PROFILE_FIELDS`, `resolve_vision_profile` from `katrain.vision.model_profiles`.
  - Expose `resolve_profile(model_path: str = "", **overrides: Any) -> tuple[str, dict[str, Any]]`.
  - Wrap dataclass-generated `__init__` on `VisionServiceConfig` using `inspect.signature(_dataclass_init).bind(self, *args, **kwargs)` so class attributes (`VisionServiceConfig.frame_average == 8`, etc.), `dataclasses.fields()`, `dataclasses.asdict()`, and `dataclasses.replace()` remain 100% compatible while unpassed profile fields populate from `resolve_vision_profile(self.model_path, explicit_overrides)`. Store `_resolved_profile` and `_explicit_fields` via `object.__setattr__` and expose `@property def resolved_profile(self) -> str`.
  - Add `apply_profile(self, model_path: str | None = None, **overrides: Any) -> str` for any runtime/hot-reload update preserving `_explicit_fields`.
- In `katrain/web/server.py`:
  - Add `--vision-move-fast-frames` (`type=int, default=None`) in `build_parser()` right after `--vision-move-frames`.
  - In `run_web()`, forward `if args.vision_move_fast_frames is not None: vision_kwargs["move_confirm_fast_frames"] = args.vision_move_fast_frames`.
  - Verify all `--vision-*` profile-backed CLI flags keep `default=None` so unset flags never enter `vision_kwargs`.
- In `spec/KaTrain.spec`:
  - Add `(f"{base_path}/vision/models/vision_profiles.json", "katrain/vision/models"),` to `datas`.

- [ ] **Step 5: Run tests to verify GREEN**

Run: `KATRAIN_DATABASE_URL=sqlite:///:memory: /opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q tests/test_vision/test_model_profiles.py tests/test_vision/test_config_service.py tests/test_vision/test_move_detector.py tests/test_vision/test_sustain_threshold.py tests/test_vision/test_parallax_wiring.py tests/web_ui/test_led_brightness_loop.py`
Expected: PASS.

- [ ] **Step 6: Commit Task 1**

```bash
git add katrain/vision/models/vision_profiles.json katrain/vision/model_profiles.py katrain/vision/config_service.py katrain/web/server.py spec/KaTrain.spec tests/test_vision/test_model_profiles.py tests/test_vision/test_config_service.py
git commit -m "feat(vision): add per-model vision profiles with default fallback and CLI fast-frames flag"
```

---

### Task 2: Bypass 8-Frame Averaging & All Redundant Witness NPU Calls When `frame_average <= 1`

**Files:**
- Modify: `katrain/vision/worker_inprocess.py:788-801,1065-1188,1924-1955,2054-2065,2093,2304-2309,2413-2494`
- Modify: `katrain/vision/worker.py:371-378,634-640,729-735`
- Modify: `tests/test_vision/test_worker_safety.py`

**Interfaces:**
- Consumes `frame_average` (`FrameAverager.n`) and `move_confirm_fast_frames` / `move_confirm_fast_confidence` from `VisionServiceConfig.to_worker_config()` (Task 1).
- Produces: Zero `FrameAverager.add()` blending calls and zero redundant second `self._detector.detect()` calls across ALL unaveraged witness paths — move confirmation, `_stage_reference_candidate` (`1185`), `_maybe_capture_reference` (`1108`), `_refresh_reference` (`1141`), and `_reference_check` conflict witness (`796`) — when `isinstance(self._averager, FrameAverager) and self._averager.n <= 1`.

- [ ] **Step 1: Write failing tests in `tests/test_vision/test_worker_safety.py`**

Add focused tests covering BOTH `InProcessAdapter` and `_VisionWorkerLoop`:
1. `test_frame_average_one_bypasses_averager_add_and_skips_all_redundant_witnesses()`:
   - Configure `InProcessAdapter` with `VisionServiceConfig(model_path="repvgg_grid19_320_kl.rknn", reference_check="on", auto_exposure="off", capture_fps=100000).to_worker_config()` (`frame_average=1`, `move_confirm_fast_frames=2`, `move_confirm_fast_confidence=0.85`), enable `_reference_candidate_enabled=True` with valid `_reference_target` (so `_maybe_capture_reference` and `_stage_reference_candidate` both execute!):
     - Run 2 baseline empty frames (triggers `_maybe_capture_reference` once `_reference_pair` has 2 entries — verifies initial reference capture reuses `raw_frame_detections` instead of a second `detect()` call!) + 3 frames placing a high-confidence (`0.92`) stone:
     - Frame 1 (vote) + Frame 2 (`count=1`) + Frame 3 (`fast=True`, `count=2 >= 2`) confirms `ConfirmedMove` in 3 stone frames!
     - Assert `FrameAverager.add` was NEVER called (`call_count == 0`).
     - Assert `worker._detector.detect.call_count == 5` (1 per frame across 2 empty + 3 stone frames — ZERO second inference for `_maybe_capture_reference`, ZERO second inference for move confirmation witness, ZERO second inference for `_stage_reference_candidate`!), AND verify `_reference` AND `_reference_candidate` are both populated!
   - Also test `_refresh_reference` and `_reference_check` conflict witness with `frame_average=1` reuse `raw_detections` (0 extra `detect()` calls when `_witness_reference` is unpatched), while preserving monkeypatched `_witness_reference` callers (`getattr(self._witness_reference, "__func__", None) is InProcessAdapter._witness_reference`).
   - Also run `_VisionWorkerLoop` with `frame_average=1, move_confirm_fast_frames=2, move_confirm_fast_confidence=0.85`, spy on `FrameAverager.add` (assert `0` calls) and `_detector.detect` (`3` calls for 3 frames -> `ConfirmedMove` emitted).
2. Verify `frame_average=8` still runs `FrameAverager.add` and unaveraged witness (existing `test_unaveraged_single_frame_witness_blocks_averager_ghost_after_hand_leaves` stays green).

- [ ] **Step 2: Run new tests to verify RED**

Run: `/opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q tests/test_vision/test_worker_safety.py -k "frame_average_one_bypasses"`
Expected: FAIL (`FrameAverager.add` called and/or `detect.call_count > 5` from `_maybe_capture_reference` / `_stage_reference_candidate` running redundant `_witness_reference` calls).

- [ ] **Step 3: Implement bypass in `katrain/vision/worker_inprocess.py` and `katrain/vision/worker.py`**

- In `worker_inprocess.py`:
  - Compute `single_frame_unaveraged = isinstance(self._averager, FrameAverager) and self._averager.n <= 1`.
  - When `single_frame_unaveraged`: skip `self._averager.add(...)` completely; set `raw_warped = warped` (no redundant `.copy()`, since `cv2.warpPerspective` returns a fresh frame and neither `check_frame_exposure`, `enhance_for_inference`, nor diagnostics mutates `warped`).
  - For diagnostic `"contributors"` (`line 2093`): `(camera_seq,)` when `single_frame_unaveraged` else `tuple(getattr(self._averager, "contributors", ()))`.
  - Capture `raw_frame_detections = list(all_detections)` immediately after `self._detector.detect(warped)` (`line 1945`, BEFORE `drop_shadow_boxes`).
  - Helper condition for passing current-frame unaveraged detections to `_witness_reference`:
    `current_raw_detections = raw_frame_detections if (single_frame_unaveraged and self._reference_source is not None and ref_gray is not None and np.array_equal(ref_gray, self._reference_source.gray)) else None`.
  - Thread optional `raw_detections: list | None = None` into:
    - `_reference_check(..., raw_detections=current_raw_detections)` (`2054` -> `796`)
    - `_maybe_capture_reference(..., raw_detections=current_raw_detections)` (`2061` -> `1108`, and forwarded to `_refresh_reference(..., raw_detections=raw_detections)` at `1089` -> `1141`)
    - `_stage_reference_candidate(..., raw_detections=...)` (`2464` & `2487` -> `1185`), passing `raw_witness_detections` if `should_witness` else `current_raw_detections`!
    At each of those 4 `_witness_reference` callsites (`796, 1108, 1141, 1185`), pass `detections=raw_detections` ONLY when `raw_detections is not None and getattr(self._witness_reference, "__func__", None) is InProcessAdapter._witness_reference` (matching existing `1183`).
- In `worker.py`:
  - Compute `single_frame_unaveraged = isinstance(self._averager, FrameAverager) and self._averager.n <= 1`.
  - When `single_frame_unaveraged`: set `raw_warped = None` (skips `warped.copy()`) and skip `self._averager.add(warped)`.
  - Keep `should_witness` gated by `isinstance(self._averager, FrameAverager) and self._averager.n > 1 and len(self._averager._frames) > 1` on both monitor (`634`) and game (`729`) confirmation paths.

- [ ] **Step 4: Run worker safety & reference frame & local confirmation suites to verify GREEN**

Run: `/opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q tests/test_vision/test_worker_safety.py tests/test_vision/test_reference_frame.py tests/test_vision/test_local_confirmation_window.py`
Expected: PASS.

- [ ] **Step 5: Commit Task 2**

```bash
git add katrain/vision/worker_inprocess.py katrain/vision/worker.py tests/test_vision/test_worker_safety.py
git commit -m "perf(vision): bypass FrameAverager and all redundant unaveraged witness NPU passes when frame_average <= 1"
```

---

### Task 3: Add `frame_unusable_reason` Across IPC, `VisionService`, and Both Workers

**Files:**
- Modify: `katrain/vision/ipc.py:100-108`
- Modify: `katrain/vision/service.py:1033-1064`
- Modify: `katrain/vision/worker_inprocess.py:482,1638-1640,1691-1706,1743-1792,1861-1908,2077,2156-2164,2620-2633,2758-2798,2830-2900,3172-3279,3303-3310`
- Modify: `katrain/vision/worker.py:184,192,317-321,334-338,513-520,788,860-893,1038-1070,1159-1261,1380-1416`
- Modify: `tests/test_vision/test_worker_safety.py:567-579` (add `"frame_unusable_reason": ""` and new reason-tracking tests)

**Interfaces:**
- Produces in `katrain/vision/ipc.py`:
  - `WorkerStatus.frame_unusable_reason: str = ""`
- Produces in `katrain/vision/service.py`:
  - `get_board_observation_details()` includes `"frame_unusable_reason": ""` (under `usb_business_blocked`) or `str(getattr(status, "frame_unusable_reason", "") or "")`.
- Produces in `worker_inprocess.py` & `worker.py`:
  - `_STICKY_FAILURE_REASONS = frozenset({"board_lost", "degraded", "exposure", "camera_dropout"})`: only sticky physical-loss reasons survive subsequent `not motion_stable` frames when no valid board is available; transient control states (`"paused"`, `"hint_gate"`, `"idle"`, `"usb_recovery"`) are never sticky once their condition clears.
  - When `usable=True`: `self._frame_unusable_reason = ""`.
  - When `usable=False`: strictly `"motion"` ONLY on transient motion (`not still`) when no sticky physical failure and no active pause (`self._paused`) holds; explicit non-motion strings (`"board_lost"`, `"camera_dropout"`, `"exposure"`, `"paused"`, `"degraded"`, `"hint_gate"`, `"usb_recovery"`, `"idle"`) at every non-motion site.
  - On stable `self._paused == True` frames (when `board_detected`, `exposure_ok`, and `sync_state not in ("board_lost", "degraded")`), **keep `detected_board` populated** (`observed_board.tolist()`) while setting `frame_usable=False, frame_unusable_reason="paused"`, so `PhysicalPlayOrchestrator._tick_awaiting_removal()` (`get_detected_board()`) continues receiving live board state during `PAUSE_REASON_AWAITING_REMOVAL`.
  - In `worker_inprocess.py`: track `self._last_published_board: np.ndarray | None` — update it ONLY after `2157` when `self._frame_usable` is `True` (not at `2077`), and clear it to `None` on physical/non-paused failures (`"exposure"`, `"degraded"`, `"board_lost"`, `"camera_dropout"`, `"hint_gate"`, `"usb_recovery"`, `"idle"`) AND on `begin_usb_recovery`, `_reset_local_accumulators` / `FINISH_HINT_LIGHTING`, `BIND`, `UNBIND`, `RESAMPLE_CONFLICT`, `RESET_SYNC` (without nulling `_last_stable_board`), `SET_MONITOR(False)`, `SET_GAME_OVER(ended=True)`. At line `2675`, call `self._publish_status(observed_board if (self._frame_usable or self._frame_unusable_reason == "paused") else None)`, and inside `_publish_status(observed_board)` publish `observed_board.tolist()` when `observed_board is not None`, else `self._last_published_board.tolist()` when `getattr(self, "_frame_unusable_reason", "") == "motion"` and `getattr(self, "_last_published_board", None) is not None`, else `None`. Use `getattr(self, ..., default)` wherever `__new__`-constructed test workers can read new attributes.
  - In `worker.py`:
    - Keep `self._last_detected_board` populated on `"paused"` (stable visible board) and on `"motion"`, and clear `self._last_detected_board = None` on all other non-motion failures (`"board_lost"`, `"camera_dropout"`, `"hint_gate"`, `"idle"`, `"degraded"`), `UNBIND` (`1050`), `SET_MONITOR(active=False)` (`1199`), and `SET_GAME_OVER(ended=True)` (`1214`), while keeping it across `RESET_SYNC` (`1159`).
    - In `_maybe_publish_status()`: track last published `(frame_usable, frame_unusable_reason, last_detected_board is not None)` using `getattr(self, ..., default)` and bypass the 1.0s throttle whenever it changes; also call `self._maybe_publish_status(force=True)` immediately BEFORE `self._emit_event(confirmed)` at `worker.py:788` (after `claim_confirmed_move` succeeds) so `_status_queue` holds the matching `observation_seq` and `detected_board` before the 20ms poller wakes on `_event_queue`.

- [ ] **Step 1: Write failing tests in `tests/test_vision/test_worker_safety.py`**

Update `test_vision_service_observation_details_expected_player_and_resample_conflict` (`"frame_unusable_reason": ""` in expected dict) and add tests covering both `InProcessAdapter` and `_VisionWorkerLoop`:
1. `test_worker_frame_unusable_reason_distinguishes_motion_from_real_failures()`:
   - Usable frame -> `frame_usable=True, frame_unusable_reason=""`
   - Motion (`_motion_is_stable` False, `frame is not None`) immediately after usable frame -> `frame_usable=False, frame_unusable_reason="motion"`, `observation_seq` unchanged, `detected_board` still holds last published board (in `worker.py`, published immediately without 1.0s throttle stall even when `_last_status_time` is recent!).
   - Recovery to usable frame -> `frame_usable=True, frame_unusable_reason=""` (in `worker.py`, also published immediately).
   - `board_lost` (`_warp_frame` -> `(None, False)` / `find_focus` -> `(None, False)`) -> `frame_usable=False, frame_unusable_reason="board_lost"`, `detected_board is None`.
   - Subsequent motion frame while `board_lost` is active on the same `observation_seq` -> `frame_unusable_reason` STAYS `"board_lost"` and `detected_board is None` (never downgraded to `"motion"`!).
   - `camera_dropout` (`frame is None`), `usb_recovery` (`_usb_waiting_fresh` in `worker_inprocess.py`), `exposure` (blown-out 255 frame & `local_window` bad light in `worker_inprocess.py`), `degraded` (`sync_state == "degraded"`), `hint_gate`, and `idle` (`not needs_frames()`) each produce their exact non-motion `frame_unusable_reason` and clear `detected_board`.
   - `paused` (`_paused=True`) produces `frame_usable=False, frame_unusable_reason="paused"` while preserving live `detected_board` on visible stable frames (required for `PhysicalPlayOrchestrator._tick_awaiting_removal()`), and stays `"paused"` during motion while paused, yet still fails closed in `_validate_physical_submission`.
   - Verify transient `"paused"` -> `RESUME_DETECTION` (`_paused=False`) followed immediately by motion sets `frame_unusable_reason == "motion"` (not stuck in `"paused"`), and `ConfirmedMove` in `worker.py` immediately publishes updated `observation_seq` and `detected_board`.
2. `test_get_board_observation_details_exposes_frame_unusable_reason()` covering normal + `usb_business_blocked` (`""`).

- [ ] **Step 2: Run tests to verify RED**

Run: `/opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q tests/test_vision/test_worker_safety.py -k "frame_unusable_reason or observation_details"`
Expected: FAIL (`WorkerStatus` / `get_board_observation_details` missing `frame_unusable_reason`).

- [ ] **Step 3: Implement `frame_unusable_reason` in `ipc.py`, `service.py`, `worker_inprocess.py`, and `worker.py`**

- Check EVERY `self._frame_usable` and lifecycle site in `worker_inprocess.py` (`482, 1639, 1691, 1745, 1754, 1788, 1870-1892, 1901, 2157, 2623, 2628, 2631, 2830-2900, 3172-3279, 3308`) and `worker.py` (`184, 319, 335, 514, 788, 862, 891, 1038-1070, 1159-1261, 1380-1416`).
- Check `katrain/web/api/v1/endpoints/vision.py` (`GET /detected-board`) — do NOT alter its strict JSON schema tested by `tests/test_vision_api.py:275`.

- [ ] **Step 4: Run tests to verify GREEN**

Run: `KATRAIN_DATABASE_URL=sqlite:///:memory: /opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q tests/test_vision/ tests/test_vision_api.py`
Expected: PASS.

- [ ] **Step 5: Commit Task 3**

```bash
git add katrain/vision/ipc.py katrain/vision/service.py katrain/vision/worker_inprocess.py katrain/vision/worker.py tests/test_vision/test_worker_safety.py
git commit -m "feat(vision): track explicit frame_unusable_reason across worker, IPC, and observation details"
```

---

### Task 4: Fix `_validate_physical_submission` Motion Race & Tighten `_vision_move_poller` Sleep

**Files:**
- Modify: `katrain/web/server.py:6012-6026,6759`
- Modify: `tests/test_vision_move_poller.py`
- Modify: `tests/test_physical_move_safety_acceptance.py`

**Interfaces:**
- Consumes `details["frame_unusable_reason"]` from `VisionService.get_board_observation_details()` (Task 3).
- Updates `_validate_physical_submission` (`katrain/web/server.py:6012-6026`) and `_vision_move_poller` (`katrain/web/server.py:6759`, `0.1` -> `0.02`).

- [ ] **Step 1: Write failing tests in `tests/test_vision_move_poller.py` and `tests/test_physical_move_safety_acceptance.py`**

1. In `tests/test_vision_move_poller.py`:
   - `test_poller_allows_same_seq_transient_motion_race_when_stone_and_parent_valid()`:
     `WorkerStatus(detected_board=valid_board, observation_seq=10, frame_usable=False, frame_unusable_reason="motion", sync_state="synced", expected_node_id=node_id)` with `ConfirmedMove(..., observation_seq=10)` commits cleanly (`delay == 0.0`) on both platform and free-AI modes.
   - `test_poller_still_fails_closed_on_motion_race_edge_cases()`:
     Parametrized reject tests (`delay == 0.5`, zero submits):
     - `observed_seq=11` > `move_seq=10` even with `reason="motion"`
     - `move_seq=0` even with `reason="motion"`
     - `detected_board=None` even with `reason="motion"` and `observed_seq == move_seq`
     - `stone_missing` / `wrong_color` even with `reason="motion"` and `observed_seq == move_seq`
     - `sync_state="board_lost"` even with `reason="motion"` and `observed_seq == move_seq`
     - Non-motion reasons (`"board_lost"`, `"camera_dropout"`, `"exposure"`, `"paused"`, `"degraded"`, `"hint_gate"`, `"idle"`, `"usb_recovery"`, `""`) with `observed_seq == move_seq`!
2. In `tests/test_physical_move_safety_acceptance.py`:
   - End-to-end real `InProcessAdapter` Scenario 12 (`test_confirmed_move_followed_by_motion_frame_commits_without_500ms_retry`):
     Frame 1..4 confirms move at `obs=k` (`still=1`); frame 5 simulates hand/sleeve motion (`_motion_is_stable = False`, `frame_usable=False`, `frame_unusable_reason="motion"`, `observation_seq == k`) before `_handle_confirmed_move` runs -> commits immediately (`delay == 0.0`, `logical_submits == 1`), PLUS verify Scenario 11 (`board_lost`) still rejects with `delay == 0.5`.

- [ ] **Step 2: Run new tests to verify RED**

Run: `KATRAIN_DATABASE_URL=sqlite:///:memory: /opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q tests/test_vision_move_poller.py -k "motion_race" tests/test_physical_move_safety_acceptance.py -k "motion_frame_commits"`
Expected: FAIL (`delay == 0.5` due to `observation_unusable`).

- [ ] **Step 3: Implement guard fix and `0.02s` poller sleep in `katrain/web/server.py`**

- In `_validate_physical_submission` (`katrain/web/server.py:6012-6026`):
  Read `frame_unusable_reason = str(details.get("frame_unusable_reason", "") or "") if details is not None else ""`.
  Compute:
  ```python
  motion_race_allowed = (
      details is not None
      and (not frame_usable)
      and frame_unusable_reason == "motion"
      and move_seq > 0
      and observed_seq == move_seq
      and details.get("sync_state") not in ("board_lost", "degraded")
  )
  ```
  Gate `observation_unusable` on `if details is None or (not frame_usable and not motion_race_allowed):` while keeping `if observed_raw is None:` and ALL downstream stone-presence, stone-color, and parent-board checks unchanged.
- In `_vision_move_poller` (`katrain/web/server.py:6759`): change `await asyncio.sleep(0.1)` -> `await asyncio.sleep(0.02)`.

- [ ] **Step 4: Run poller, acceptance, and API suites to verify GREEN**

Run: `KATRAIN_DATABASE_URL=sqlite:///:memory: /opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q tests/test_vision_move_poller.py tests/test_physical_move_safety_acceptance.py tests/test_vision_api.py`
Expected: PASS (100% including Scenario 11 and `test_poller_fails_closed_when_observation_unusable_or_wrong_color_or_parent_invalid_on_platform_game`; note `tests/test_engine_physical_integration.py` has 7 pre-existing failures on `3e1d7a9e7` unrelated to vision profiles/guard).

- [ ] **Step 5: Commit Task 4**

```bash
git add katrain/web/server.py tests/test_vision_move_poller.py tests/test_physical_move_safety_acceptance.py
git commit -m "fix(vision): avoid false observation_unusable on same-seq motion race and poll at 20ms"
```

---

### Task 5: Align `smartbox-software` Provisioning Drop-in & Golden-Preflight Contract

**Files (in `/Users/fan/Repositories/smartbox-software`):**
- Modify: `/Users/fan/Repositories/smartbox-software/provisioning/systemd/smartbox-katrain.service.d/20-vision-led.conf`
- Modify: `/Users/fan/Repositories/smartbox-software/provisioning/provision.sh:1951-1962` (`validate_katrain_vision_service_contract`)
- Modify: `/Users/fan/Repositories/smartbox-software/provisioning/tests/test_vision_led_provisioning.py:118-135,330-346`

*(Note: Keep `smartbox-software` changes cleanly unstaged/reviewed in `/Users/fan/Repositories/smartbox-software` during SDD so the final whole-branch Pro reviewer inspects both diffs, then commit & push together with `vendor/katrain` submodule bump in Step 3 of the 4-step release workflow — never touch `smartbox-gomoku.service.d/20-vision-led.conf` or unrelated files.)*

- [ ] **Step 1: Add failing provisioning assertions in `provisioning/tests/test_vision_led_provisioning.py`**

- Assert `--vision-confidence`, `--vision-confidence-keep`, and `--vision-ambiguous-confidence` do NOT appear in `provisioning/systemd/smartbox-katrain.service.d/20-vision-led.conf` (`test_vision_led_dropin_reset_and_flags`), while keeping `--vision-model /opt/smartbox/share/katrain-vision/repvgg_grid19_320_kl.rknn`, `--vision-enhance off`, `--vision-backend rknn`, `--vision-auto-exposure hardware`.
- Extend `test_golden_preflight_rejects_conflicting_effective_high_priority_override` to verify `validate_katrain_vision_service_contract` rejects `--vision-confidence 0.40`, `--vision-confidence-keep 0.30`, and `--vision-ambiguous-confidence 0.42`.

- [ ] **Step 2: Run provisioning tests to verify RED**

Run: `/opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q /Users/fan/Repositories/smartbox-software/provisioning/tests/test_vision_led_provisioning.py`
Expected: FAIL (legacy flags still present in `20-vision-led.conf` and allowed by `validate_katrain_vision_service_contract`).

- [ ] **Step 3: Update `20-vision-led.conf` and `provision.sh`**

- Remove `--vision-confidence 0.40 --vision-confidence-keep 0.30 --vision-ambiguous-confidence 0.42 \` from `/Users/fan/Repositories/smartbox-software/provisioning/systemd/smartbox-katrain.service.d/20-vision-led.conf`.
- In `/Users/fan/Repositories/smartbox-software/provisioning/provision.sh` (`validate_katrain_vision_service_contract`), add `("--vision-confidence", [])`, `("--vision-confidence-keep", [])`, `("--vision-ambiguous-confidence", [])` to `contracts` so legacy YOLO overrides cannot be silently reintroduced.

- [ ] **Step 4: Run provisioning + Gomoku contract tests to verify GREEN**

Run:
```bash
/opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q \
  /Users/fan/Repositories/smartbox-software/provisioning/tests/test_vision_led_provisioning.py \
  /Users/fan/Repositories/smartbox-software/provisioning/tests/test_gomoku_vision_provisioning.py
cd /Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-vision-profiles-fast-confirm-guard && \
PYTHONPATH="/Users/fan/.gemini/antigravity-cli/worktrees/e553def7-a271-4072-809f-fd32c73e11ae/feat-vision-profiles-fast-confirm-guard:/Users/fan/Repositories/smartbox-software/gomoku/api" \
  /opt/miniconda3/envs/py311_smartbox/bin/python -m pytest -q \
  /Users/fan/Repositories/smartbox-software/gomoku/api/tests/test_vision_katrain_contract.py
```
Expected: PASS (100%; note `provisioning/tests/test_gomoku_deploy_vision_contract.py` and `test_katrain_deploy_camera_readiness.py` have 17 pre-existing regex failures on `smartbox-software` `e75b92b2` against refactored `scripts/deploy-main-to-rk3562.sh`).
