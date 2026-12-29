# RK3562 实体棋盘落子防错配完整修复实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 彻底封堵从相机采帧、YOLO 推理、格点投影、投票与参考帧、对局写入到平台提交与前端弹窗恢复全链路中的错手、重复发手与旧节点越权漏洞，同时保住正常落子延迟与全部合法提子场景。

**Architecture:** 依托共享物理盘规则校验（复用 KaTrain 唯一真规则 `Game._validate_move_and_update_chains`）、颜色绑定的格点归属/峰值统计、按当前执色与未投票否决约束的 `MoveDetector`、相机帧去重 + 邻域参考洁净度 + 独立未平均单帧见证、平台网关锁内原子预留与通用真人防重发、以及与自动识别共用服务端核验的前端冲突点选/节点失效清理。每项能力按 7 个可独立验证与评审的 Task 渐进落地，不改原有未涉足模式（monitor/tsumego/gomoku）的既定语义。

**Tech Stack:** Python 3.13, FastAPI, NumPy, OpenCV, KaTrain Go rules (`katrain/core/game.py`), pytest, React, TypeScript, Material UI, Vitest, Vite (`build:kiosk-2d`).

**Spec:** [output/pdf/rk3562-golaxy-incident-review.pdf](output/pdf/rk3562-golaxy-incident-review.pdf) & [output/pdf/rk3562-golaxy-gemini-review-prompt.md](output/pdf/rk3562-golaxy-gemini-review-prompt.md) (baseline `bf783b6534a61562b94497dd4046ec4f5e5f9599`, exit-patch commit `b863a2c371f343b5c7849e2f0ff5e3c0ec283c0d`)

## Global Constraints

- 最高优先级红线：**错误历史实发请求数 = 0**，**有状态平台（OGS / 真人对弈）重复落子数 = 0**。
- 正常体验底线：高置信正常单子在 RK3562（2.3–3 fps）下保持 2–3 帧确认，不得引入 8 帧无重叠均帧把确认耗时拖到 >3 秒；合法提子必须同时支持**0 颗已提、部分已提、全部已提**（含 ≥10 子大龙已提空不触发 `BOARD_LOST`）。
- 锁顺序不变量：跨锁场景一律先取 `session.lock`，再取 `session.katrain.ai_ladder_commit_lock`（与 `katrain/web/core/local_confirmation.py:67` 一致），严禁反序加锁。
- 向后兼容不变量：未传新可选参数的旧调用方（`BoardStateExtractor.detections_to_board`、`MoveDetector.detect_new_move`、`PlatformCommandGateway.play_move`、无 `camera_seq` 的 mock 相机、monitor/tsumego/gomoku 模式）保持既有行为和旧测试全部通过。
- 物理到电子唯一守卫：自动提交、疑似子确认、错盘采纳、多候选点选全部收敛到同一服务端物理+棋谱+`caught_up` 校验路径。
- 代码格式：Python 遵循 Black 120 列宽（`black -l 120` 涉及文件），TypeScript 通过 `npx tsc --noEmit` 与 `npm run build:kiosk-2d`。
- 已知基线环境边界：本机当前未隔离配置下 `tests/test_engine_physical_integration.py` 存在 7 项预存失败、`tests/test_physical_play_recovery.py::test_scoped_recovery_refreshes_live16_and_waits_for_exact_ack_without_play` 存在 1 项预存断言差异，且 `evidence/replay.py` 专门复现旧 bug 断言；禁止破坏或掩盖原有无关测试，所有新增及被修改模块对应测试必须 100% PASS。

## Review Focus

1. **空旷中腹手/袖悬停单点高分（无已有子缺失）**：参考帧 5×5 邻域无子空格出现 ≥2 格 `zncc < REFERENCE_ZNCC`（或 `NaN`）时，禁止走自动提交（Task 4 + Task 7）。
2. **大龙提子（≥10 颗）与部分提子（4 颗中先拿走 2 颗）**：缺失集 `M ⊆ legal_captures(parent, move)` 时放行落子且不触发 `BOARD_LOST`（Task 3 + Task 7）。
3. **对手应手亮灯期间提前落己方子**：亮灯期 `_reference_source is None` 不消耗冲突见证预算、不污染 `_ref_disputed`，熄灯后真子正常自动确认（Task 4 + Task 7）。
4. **同执色父节点切换 / Pass 后同盘面切节点 / 旧弹窗跨手点击**：`SET_EXPECTED_BOARD` 节点变更清候选，`visionRecovery.ts` `node_advanced` 清旧弹窗，`gateway.play_move` 在 `session.lock` 内原子校验 `expected_node_id` 与 `expected_color == ctx.my_color`（Task 4 + Task 5 + Task 6 + Task 7）。
5. **非 OGS 真人平台超时/回执不明**：`gateway.py` 通用真人分支不得 `clear_pending()` 或允许视觉自动重发，必须置 `needs_resync=True` 并先对账（Task 5 + Task 7）。

---

### Task 1: 格点投影、颜色绑定置信度、Spill/Sticky 安全与色不变性豁免

**Files:**
- Modify: `katrain/vision/board_state.py:130-454`
- Test: `tests/test_vision/test_board_state.py`

**Interfaces:**
- Produces in `katrain/vision/board_state.py`:
  - `@dataclass(frozen=True) class CellAssignment`: `color: int`, `confidence: float`, `is_spilled: bool`, `offset: float`, `raw_cell: tuple[int, int] | None`
  - `BoardStateExtractor.detections_to_board_detailed(self, detections: list[Detection], img_w: int, img_h: int, occupancy_aware: bool = False, masked_cells: set | None = None, prev_board: np.ndarray | None = None, add_threshold: float | None = None, sticky_board: np.ndarray | None = None, expected_board: np.ndarray | None = None) -> tuple[np.ndarray, dict[tuple[int, int], CellAssignment]]`
  - `BoardStateExtractor.detections_to_board(self, detections: list[Detection], img_w: int, img_h: int, occupancy_aware: bool = False, masked_cells: set | None = None, prev_board: np.ndarray | None = None, add_threshold: float | None = None, sticky_board: np.ndarray | None = None, expected_board: np.ndarray | None = None) -> np.ndarray`（委托 `detections_to_board_detailed` 返回 `board`）
  - `BoardStateExtractor.cell_color_confidences(self, detections: list[Detection], img_w: int, img_h: int) -> dict[tuple[int, int, int], float]`（按 `(row, col, color)` 索引最高分，其中 `color = det.class_id + 1`）

- [ ] **Step 1: Write the failing tests in `tests/test_vision/test_board_state.py`**

```python
def test_off_board_detection_does_not_sticky_attach_to_border_stone():
    ext = BoardStateExtractor(BoardConfig(margin_cells=1.0))
    # Board stone at (0, 0) previously observed
    sticky = np.zeros((19, 19), dtype=int)
    sticky[0, 0] = BLACK
    # Off-board margin detection at grid (-0.6, -0.6) -> on_board=False, but distance to (0,0) <= STICKY_RADIUS? No, test (-0.52, 0.0) dist=0.52 <= 0.65
    px, py = grid_to_pixel_float(-0.52, 0.0, 1000, 1000, ext.config)
    det = Detection(x_center=px, y_center=py, class_id=0, confidence=0.90)
    board, details = ext.detections_to_board_detailed(
        [det], 1000, 1000, occupancy_aware=True, sticky_board=sticky
    )
    assert board[0, 0] == EMPTY
    assert (0, 0) not in details


def test_spill_does_not_write_into_masked_lit_empty_cell():
    ext = BoardStateExtractor()
    px_main, py_main = grid_to_pixel_float(5.0, 5.0, 1000, 1000, ext.config)
    px_col, py_col = grid_to_pixel_float(5.45, 5.0, 1000, 1000, ext.config)
    d1 = Detection(x_center=px_main, y_center=py_main, class_id=0, confidence=0.95)
    d2 = Detection(x_center=px_col, y_center=py_col, class_id=0, confidence=0.85)
    # Masked empty neighbor (5, 6) must not receive spilled d2; nor sub-add cell below add_threshold
    board, details = ext.detections_to_board_detailed(
        [d1, d2], 1000, 1000, occupancy_aware=True, masked_cells={(5, 6)}, add_threshold=0.5
    )
    assert board[5, 5] == BLACK
    assert board[5, 6] == EMPTY
    assert (5, 6) not in details


def test_detections_to_board_detailed_binds_exact_color_confidence_and_spill_flag():
    ext = BoardStateExtractor()
    px1, py1 = grid_to_pixel_float(4.02, 4.01, 1000, 1000, ext.config)
    px2, py2 = grid_to_pixel_float(4.40, 4.00, 1000, 1000, ext.config)
    d1 = Detection(x_center=px1, y_center=py1, class_id=0, confidence=0.92)
    d2 = Detection(x_center=px2, y_center=py2, class_id=1, confidence=0.80)
    board, details = ext.detections_to_board_detailed([d1, d2], 1000, 1000, occupancy_aware=True)
    assert board[4, 4] == BLACK
    assert details[(4, 4)].color == BLACK
    assert details[(4, 4)].confidence == pytest.approx(0.92)
    assert details[(4, 4)].is_spilled is False
    # d2 spilled to (4, 5)
    assert board[4, 5] == WHITE
    assert details[(4, 5)].color == WHITE
    assert details[(4, 5)].confidence == pytest.approx(0.80)
    assert details[(4, 5)].is_spilled is True


def test_cell_color_confidences_separates_black_and_white_on_same_cell():
    ext = BoardStateExtractor()
    px, py = grid_to_pixel_float(3.0, 3.0, 1000, 1000, ext.config)
    b_det = Detection(x_center=px, y_center=py, class_id=0, confidence=0.45)
    w_det = Detection(x_center=px, y_center=py, class_id=1, confidence=0.88)
    cmap = ext.cell_color_confidences([b_det, w_det], 1000, 1000)
    assert cmap[(3, 3, BLACK)] == pytest.approx(0.45)
    assert cmap[(3, 3, WHITE)] == pytest.approx(0.88)


def test_color_flip_releases_immediately_when_expected_board_changed():
    ext = BoardStateExtractor()
    prev = np.zeros((19, 19), dtype=int)
    prev[2, 2] = BLACK
    expected = np.zeros((19, 19), dtype=int)  # captured or expected empty/different
    px, py = grid_to_pixel_float(2.0, 2.0, 1000, 1000, ext.config)
    w_det = Detection(x_center=px, y_center=py, class_id=1, confidence=0.85)
    board, details = ext.detections_to_board_detailed(
        [w_det], 1000, 1000, occupancy_aware=True, prev_board=prev, expected_board=expected
    )
    assert board[2, 2] == WHITE
    assert details[(2, 2)].color == WHITE
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run --no-sync pytest tests/test_vision/test_board_state.py -k "sticky_attach or spill_does_not_write or detailed_binds or cell_color_confidences or color_flip_releases_immediately" -v`
Expected: FAIL with `AttributeError: 'BoardStateExtractor' object has no attribute 'detections_to_board_detailed'`.

- [ ] **Step 3: Implement `CellAssignment`, `detections_to_board_detailed`, `cell_color_confidences`, sticky/spill/color-flip guards in `katrain/vision/board_state.py`**

- Add `@dataclass(frozen=True) class CellAssignment` (`color`, `confidence`, `is_spilled`, `offset`, `raw_cell`).
- Add `detections_to_board_detailed(...)` and delegate `detections_to_board(...)` to it while keeping full signature backward compatibility (`expected_board: np.ndarray | None = None`).
- In `_assign_occupancy_aware`: check `if not on_board: continue` BEFORE `_sticky_cell(...)`.
- Before committing a spilled detection to `(ny, nx)` (`board_state.py:373-377`), reject if `(masked_cells and (ny, nx) in masked_cells and (prev_board is None or int(prev_board[ny][nx]) == EMPTY))` or `not self._passes_hysteresis(det, ny, nx, prev_board, add_threshold)`.
- Track `assignments[(r, c)]` for direct placements (`is_spilled=False`), spilled placements (`is_spilled=True`), legacy mode placements, and sustained cells (preserving best matching-color detection confidence or `0.0`).
- In the color-flip invariant block (`board_state.py:398-421`), if `expected_board is not None and int(expected_board[r, c]) != int(prev_board[r, c])`, discard `cell` from `_color_flip_streak`, add to `_color_flip_released`, and do NOT revert `board[r, c]` back to `prev_board[r, c]` (and if `cell in assignments`, keep its new color assignment). Also revert `assignments[r, c]` if color-flip reverts `board[r, c]` back to `prev_board[r, c]`.
- Add `cell_color_confidences(self, detections, img_w, img_h) -> dict[tuple[int, int, int], float]` returning max confidence keyed by `(row, col, det.class_id + 1)`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --no-sync pytest tests/test_vision/test_board_state.py tests/test_vision/test_board_state_masking.py tests/test_vision/test_board_state_shadow.py tests/test_vision/test_board_state_parallax.py -q`
Expected: PASS (0 failures, 0 warnings).

- [ ] **Step 5: Commit**

```bash
uv run --no-sync black -l 120 katrain/vision/board_state.py tests/test_vision/test_board_state.py
git add katrain/vision/board_state.py tests/test_vision/test_board_state.py
git commit -m "fix(vision): bind cell assignment metadata and harden sticky/spill/color-flip guards"
```

---

### Task 2: 按回合候选竞争拦截、冲突状态输出与颜色绑定峰值置信度

**Files:**
- Modify: `katrain/vision/move_detector.py:85-474`
- Test: `tests/test_vision/test_move_detector.py`

**Interfaces:**
- Consumes: Task 1's `(row, col, color)` color-bound confidence dictionary convention.
- Produces in `katrain/vision/move_detector.py`:
  - `UNVOTED_VETO_MAX_FRAMES = 2`
  - `PendingConfidencePeak.observe(self, pending: tuple[int, int, int] | None, conf_map: dict) -> None` (tracks `(row, col, color)`, prefers `conf_map.get((r, c, clr))`, falls back to `conf_map.get((r, c))` for legacy callers)
  - `PendingConfidencePeak.gate_confidence(self, row: int, col: int, instant_conf: float, color: int | None = None) -> float`
  - `PendingConfidencePeak.peak_for(self, pending: tuple[int, int, int] | None) -> float | None`
  - `MoveDetector.detect_new_move(self, board: np.ndarray, ignore_cells: set | None = None, *, required_frames: int | None = None, expected_color: int | None = None, unvoted_veto_cells: set[tuple[int, int, int]] | None = None, spill_cells: set[tuple[int, int]] | None = None) -> tuple[int, int, int] | None`
  - `MoveDetector.conflict_candidates -> tuple[tuple[int, int, int], ...]`
  - `MoveDetector.in_conflict -> bool`
  - `MoveDetector.clear_candidates(self) -> None`

- [ ] **Step 1: Write the failing tests in `tests/test_vision/test_move_detector.py`**

```python
def test_e11_o17_staggered_same_color_competition_blocks_fast_confirm_then_recounts_o17():
    det = MoveDetector(consistency_frames=5, miss_grace=2)
    board = np.zeros((19, 19), dtype=int)
    det.detect_new_move(board, expected_color=1)
    # Frame 1: E11 (8,4) arrives alone
    board[8, 4] = 1
    assert det.detect_new_move(board, expected_color=1, required_frames=3) is None
    # Frame 2: O17 (2,13) also arrives -> same-color competition must block E11
    board[2, 13] = 1
    assert det.detect_new_move(board, expected_color=1, required_frames=3) is None
    # Frame 3: both still present -> still blocked (not E11!)
    assert det.detect_new_move(board, expected_color=1, required_frames=3) is None
    # E11 disappears; O17 must recount cleanly from frame 1 (miss_grace expires E11 after >2 misses or O17 waits)
    board[8, 4] = 0
    # While E11 is still inside miss_grace, competition still holds; once E11 ages out, O17 resets to count=1 and needs fresh frames
    results = []
    for _ in range(7):
        results.append(det.detect_new_move(board, expected_color=1, required_frames=3))
    assert results[:3] == [None, None, None]
    assert (2, 13, 1) in results


def test_e5_f3_one_frame_lead_blocks_e5_and_confirms_f3_after_fresh_recount():
    det = MoveDetector(consistency_frames=5, miss_grace=1)
    board = np.zeros((19, 19), dtype=int)
    det.detect_new_move(board, expected_color=2)
    b = board.copy()
    b[14, 4] = 2  # E5
    assert det.detect_new_move(b, expected_color=2) is None
    b[16, 5] = 2  # F3 arrives 1 frame later
    for _ in range(5):
        assert det.detect_new_move(b, expected_color=2) is None
    assert (16, 5, 2) in det.conflict_candidates and (14, 4, 2) in det.conflict_candidates
    # E5 disappears, F3 converges and must recount fresh frames (not confirm on frame 1 after convergence)
    b[14, 4] = 0
    assert det.detect_new_move(b, expected_color=2) is None  # E5 miss 1
    assert det.detect_new_move(b, expected_color=2) is None  # E5 miss 2 -> dropped, F3 resets to count=1
    for _ in range(3):
        assert det.detect_new_move(b, expected_color=2) is None
    assert det.detect_new_move(b, expected_color=2) == (16, 5, 2)


def test_unvoted_credible_same_color_evidence_vetoes_premature_confirm_briefly():
    det = MoveDetector(consistency_frames=3, miss_grace=2)
    board = np.zeros((19, 19), dtype=int)
    det.detect_new_move(board, expected_color=1)
    board[8, 4] = 1
    assert det.detect_new_move(board, expected_color=1) is None
    assert det.detect_new_move(board, expected_color=1) is None
    # On frame 3, O17 (2,13,1) appears in unvoted raw evidence -> blocks premature confirm for up to UNVOTED_VETO_MAX_FRAMES
    assert det.detect_new_move(board, expected_color=1, unvoted_veto_cells={(2, 13, 1)}) is None
    assert det.detect_new_move(board, expected_color=1, unvoted_veto_cells={(2, 13, 1)}) is None
    # Brief unvoted veto expires after 2 frames if O17 never enters voted board
    assert det.detect_new_move(board, expected_color=1, unvoted_veto_cells={(2, 13, 1)}) == (8, 4, 1)


def test_persistent_two_same_color_candidates_exposes_conflict_candidates():
    det = MoveDetector(consistency_frames=3, miss_grace=2)
    board = np.zeros((19, 19), dtype=int)
    det.detect_new_move(board, expected_color=1)
    board[8, 4] = 1
    board[2, 13] = 1
    for _ in range(3):
        assert det.detect_new_move(board, expected_color=1) is None
    assert set(det.conflict_candidates) == {(2, 13, 1), (8, 4, 1)}


def test_rapid_local_black_and_white_only_confirms_expected_color_first():
    det = MoveDetector(consistency_frames=3, miss_grace=2)
    board = np.zeros((19, 19), dtype=int)
    det.detect_new_move(board, expected_color=1)
    board[3, 3] = 1  # Black
    board[4, 4] = 2  # White placed rapidly
    assert det.detect_new_move(board, expected_color=1) is None
    assert det.detect_new_move(board, expected_color=1) is None
    assert det.detect_new_move(board, expected_color=1) == (3, 3, 1)


def test_pending_confidence_peak_does_not_leak_across_colors_on_same_cell():
    peak = PendingConfidencePeak()
    peak.observe((5, 5, 1), {(5, 5, 1): 0.35, (5, 5, 2): 0.90})
    assert peak.peak_for((5, 5, 1)) == pytest.approx(0.35)
    assert peak.peak_for((5, 5, 2)) is None
    assert peak.gate_confidence(5, 5, 0.30, color=1) == pytest.approx(0.35)


def test_clear_candidates_resets_streaks_without_clearing_suspicion():
    det = MoveDetector(consistency_frames=3, miss_grace=0)
    board = np.zeros((19, 19), dtype=int)
    det.detect_new_move(board)
    det.charge_carded_confirmation(1, 1)
    det.charge_carded_confirmation(1, 1)
    det.charge_carded_confirmation(1, 1)
    b = board.copy()
    b[2, 2] = 1
    det.detect_new_move(b)
    det.clear_candidates()
    assert det.pending_move is None
    assert det.is_suspect(1, 1) is True
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run --no-sync pytest tests/test_vision/test_move_detector.py -k "e11_o17_staggered or e5_f3_one_frame or unvoted_credible or persistent_two_same_color or rapid_local_black_and_white or leak_across_colors or clear_candidates" -v`
Expected: FAIL with `TypeError` / `AttributeError`.

- [ ] **Step 3: Implement turn-scoped competition, unvoted veto, conflict reporting, spill guard, and color-bound `PendingConfidencePeak` in `katrain/vision/move_detector.py`**

- When `expected_color is None`, keep exact existing behavior (plus `clear_candidates`, `conflict_candidates=()`, `in_conflict=False`).
- When `expected_color is not None`:
  - Only count `same_color_current` (`clr == expected_color`) for confirmation; age out non-matching color candidates if `expected_color` switched, or do not confirm wrong color.
  - Check competing same-color candidates across `same_color_current` and surviving `self._candidates` (`clr == expected_color`):
    - If `len(same_color_active) >= 2`: set `_in_conflict = True`, increment `_conflict_frames`, reset `_unvoted_veto_streak = 0`; once `_conflict_frames >= self.consistency_frames`, populate `_conflict_candidates = tuple(sorted(same_color_active))`; return `None` without confirming.
    - Else if `len(same_color_active) == 1` and `unvoted_veto_cells` contains any `(r, c, expected_color)` not in `same_color_active`: increment `_unvoted_veto_streak`; if `_unvoted_veto_streak <= UNVOTED_VETO_MAX_FRAMES`, set `_in_conflict = True` and return `None` (without advancing `_conflict_frames` to conflict dialog).
    - Else if `_in_conflict` was True and `len(same_color_active) == 1` (and no active unvoted veto): reset the surviving candidate's `count = 1`, `first_seen = self._frame_index`, `misses = 0`, clear `_in_conflict`, `_conflict_frames`, `_conflict_candidates`, `_unvoted_veto_streak`, and return `None` so it recounts fresh independent frames.
  - If `spill_cells` is provided and `(key[0], key[1]) in spill_cells`, do not apply `fast_needed` shortcut (`needed = self.consistency_frames`).
- Update `PendingConfidencePeak` to key on full `(row, col, color)` when 3-tuple is given (preserving backward compatibility when a 2-tuple or `(r, c)` dict is passed by legacy unit tests).

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --no-sync pytest tests/test_vision/test_move_detector.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
uv run --no-sync black -l 120 katrain/vision/move_detector.py tests/test_vision/test_move_detector.py
git add katrain/vision/move_detector.py tests/test_vision/test_move_detector.py
git commit -m "fix(vision): enforce same-color turn competition and color-bound peak confidence"
```

---

### Task 3: 共享围棋规则完整父盘与提子子集校验、LedPlanner 确切颜色熄灯、Sync 大龙提子兼容

**Files:**
- Create: `katrain/web/core/move_validation.py`
- Modify: `katrain/web/core/physical_play.py:131-145`
- Modify: `katrain/vision/sync.py:392-510`
- Test: `tests/test_move_validation.py` (create), `tests/test_physical_play.py`, `tests/test_vision/test_sync.py`

**Interfaces:**
- Produces in `katrain/web/core/move_validation.py`:
  - `@dataclass(frozen=True) class ParentBoardValidationResult`: `ok: bool`, `reason: str`, `captured_cells: frozenset[tuple[int, int]]`, `remaining_captures: frozenset[tuple[int, int]]`, `missing_unrelated: tuple[tuple[int, int, int], ...]`, `extra_unrelated: tuple[tuple[int, int, int], ...]`, `wrong_color: tuple[tuple[int, int, int, int], ...]`
  - `legal_capture_cells(game, col: int, row: int, player: str) -> frozenset[tuple[int, int]]`
  - `validate_physical_parent_board(game, expected_board: np.ndarray, observed_board: np.ndarray, move_row: int, move_col: int, move_color: int, *, allow_opposite_extra: bool = False) -> ParentBoardValidationResult`
- Produces in `katrain/vision/sync.py`:
  - `SyncStateMachine.update(self, observed_board: np.ndarray | None, mean_confidence: float = 1.0, board_detected: bool = True, timestamp: float | None = None, legal_capture_exempt: set[tuple[int, int]] | None = None) -> list[SyncEvent]`

- [ ] **Step 1: Write failing tests in `tests/test_move_validation.py`, `tests/test_physical_play.py`, and `tests/test_vision/test_sync.py`**

Create `tests/test_move_validation.py` testing:
1. `test_legal_capture_subsets_all_three_removal_states` (0 removed, 2 of 4 removed, all 4 removed -> all `ok=True` with exact `remaining_captures`).
2. `test_large_group_12_stones_captured_and_removed_passes_parent_check` (12-stone group already lifted -> `ok=True`, `remaining_captures=frozenset()`).
3. `test_unrelated_missing_or_wrong_color_or_extra_stone_fails` (`ok=False` with `missing_unrelated` / `wrong_color` / `extra_unrelated`).
4. `test_local_rapid_black_and_white_opposite_extra_allowed_only_when_legal` (valid adjacent opposite move allowed with `allow_opposite_extra=True`, suicide/occupied rejected, `allow_opposite_extra=False` rejects premature opposite stone).

Add to `tests/test_physical_play.py`:
- `test_wrong_color_at_ai_lamp_does_not_mark_observed_once_or_caught_up`.

Add to `tests/test_vision/test_sync.py`:
- `test_large_legal_capture_exempt_prevents_false_board_lost`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --no-sync pytest tests/test_move_validation.py tests/test_physical_play.py tests/test_vision/test_sync.py -k "legal_capture_subsets or wrong_color_at_ai_lamp or large_legal_capture_exempt" -v`
Expected: FAIL with `ModuleNotFoundError` / `AssertionError`.

- [ ] **Step 3: Implement `move_validation.py`, exact-color `LedPlanner` check in `physical_play.py`, and `legal_capture_exempt` in `sync.py`**

- In `katrain/web/core/move_validation.py`: reuse KaTrain's `BaseGame._validate_move_and_update_chains` on a deep-copied snapshot (`board`, `chains`, `prisoners`, `last_capture`) just like `katrain/web/platforms/gateway.py:36-78`, without mutating the game tree. Compute `captured_cells` in vision `(vr, vc)` coordinates (`vr = board_size - 1 - gtp_row`). Validate full parent board against `observed_board`: `missing_unrelated` excludes `captured_cells`, `wrong_color` catches any mismatch on occupied cells, `extra_unrelated` catches unexpected stones except a single legal opposite-color next stone when `allow_opposite_extra=True`.
- In `katrain/web/core/physical_play.py:139`: change `(expected != EMPTY) & (observed != EMPTY)` to `(expected != EMPTY) & (observed == expected)`.
- In `katrain/vision/sync.py`: pass `legal_capture_exempt` into `_compare_boards` and filter those cells from the `board_lost_threshold` missing count at `sync.py:488`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --no-sync pytest tests/test_move_validation.py tests/test_physical_play.py tests/test_vision/test_sync.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
uv run --no-sync black -l 120 katrain/web/core/move_validation.py katrain/web/core/physical_play.py katrain/vision/sync.py tests/test_move_validation.py tests/test_physical_play.py tests/test_vision/test_sync.py
git add katrain/web/core/move_validation.py katrain/web/core/physical_play.py katrain/vision/sync.py tests/test_move_validation.py tests/test_physical_play.py tests/test_vision/test_sync.py
git commit -m "fix(vision,physical): add shared Go capture-subset parent validator and exact-color LED check"
```

---

### Task 4: Vision Workers 帧去重、顺序修复、独立未平均见证、邻域参考校验与 `_ref_disputed` 修复

**Files:**
- Modify: `katrain/vision/ipc.py:66-115`
- Modify: `katrain/vision/gating.py:106-129`
- Modify: `katrain/vision/worker_inprocess.py`
- Modify: `katrain/vision/worker.py`
- Modify: `katrain/vision/service.py`
- Modify: `katrain/web/core/physical_play_orchestrator.py`
- Create: `tests/test_vision/test_worker_safety.py`
- Modify: `tests/test_vision/test_reference_frame.py`, `tests/test_vision/test_gating.py`, `tests/test_vision/test_worker_commands.py`

**Interfaces:**
- Consumes: Task 1 (`detections_to_board_detailed`, `cell_color_confidences`), Task 2 (`MoveDetector` competition/conflict/unvoted_veto/spill), Task 3 (`SyncStateMachine.update(..., legal_capture_exempt=...)`, `legal_capture_cells`).
- Produces:
  - `WorkerStatus` new fields (all with defaults): `camera_stream_generation: int = 0`, `camera_frame_seq: int = 0`, `camera_frame_ts: float = 0.0`, `frame_usable: bool = False`, `expected_node_id: int | None = None`, `conflict_id: str | None = None`, `conflict_candidates: list[list[int]] = field(default_factory=list)`.
  - `ConfirmedMove` new fields (all with defaults): `expected_node_id: int | None = None`, `camera_stream_generation: int = 0`, `camera_frame_seq: int = 0`, `conflict_id: str | None = None` (`token` remains `(self.binding_epoch, self.expected_revision, self.observation_seq)` for full backward compatibility).
  - `CommandType.RESAMPLE_CONFLICT = "resample_conflict"`.
  - `VisionService.publish_expected_from_stones(self, source, stones, board_size=19, *, expected_node_id=None, expected_player: str | None = None, force_rearm=False) -> bool`.
  - `VisionService.get_board_observation_details(self) -> dict` returning `{"board", "observation_seq", "camera_stream_generation", "camera_frame_seq", "camera_frame_ts", "frame_usable", "binding_epoch", "expected_revision", "expected_node_id", "sync_state"}`.
  - `VisionService.resample_conflict(self) -> None`.

- [ ] **Step 1: Write failing tests in `tests/test_vision/test_worker_safety.py` and `tests/test_vision/test_reference_frame.py` and `tests/test_vision/test_gating.py`**

Cover all critical worker failure modes:
1. `test_duplicate_camera_seq_does_not_advance_voting_or_confirm_in_bound_mode` (5 reads of same `(stream_generation, frame_seq)` produce 0 confirms and do not advance `observation_seq`).
2. `test_lit_lamp_period_does_not_consume_conflict_attempt_or_mark_ref_disputed` (10 frames with `_lit_points` non-empty and a real stone present; once lamp turns off, stone confirms cleanly).
3. `test_empty_center_hover_with_5x5_neighbor_zncc_anomalies_routes_to_review_not_auto_submit` (stone at center with >=2 empty neighbors in 5x5 having ZNCC < `REFERENCE_ZNCC` is blocked from auto-play).
4. `test_unaveraged_single_frame_witness_blocks_averager_ghost_after_hand_leaves` (stone present in `FrameAverager` residual but absent in raw unaveraged `warped` is rejected).
5. `test_claim_confirmed_move_failure_prevents_emit_and_force_sync` (when `_sync.claim_confirmed_move` returns `False`, neither `_emit_event(ConfirmedMove)` nor `force_sync` runs in both `InProcessAdapter` and `VisionWorkerProcess`).
6. `test_set_expected_board_node_change_on_identical_board_clears_candidates` (e.g. after Pass, `expected_node_id` changes while board matrix is identical -> `_move_detector` candidates cleared).
7. `test_persistent_competition_emits_move_conflict_with_node_and_epoch_metadata`.
8. `test_gating_blocks_bound_detection_when_sync_state_is_board_lost_or_degraded`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --no-sync pytest tests/test_vision/test_worker_safety.py tests/test_vision/test_reference_frame.py tests/test_vision/test_gating.py -v`
Expected: FAIL.

- [ ] **Step 3: Implement worker/service/orchestrator/gating/ipc updates**

Key details to implement cleanly (shared helper functions where `worker_inprocess.py` and `worker.py` share logic, e.g. in `gating.py` or a small helper module if helpful):
- `ipc.py`: add optional fields on `WorkerStatus`, `ConfirmedMove`, and `CommandType.RESAMPLE_CONFLICT`.
- `gating.py`: update `should_detect_moves` so `bound=True` returns `False` when `sync_state in ("board_lost", "degraded", "calibrating", "setup_in_progress")` (still returns `True` in `"synced"`, `"mismatch_warning"`, `"capture_pending"` so missing/extra anomalies don't break real-stone detection until board-lost/degraded!). Update `tests/test_vision/test_gating.py` if any test asserts `bound=True` with `"board_lost"`, or verify all existing tests in `test_gating.py`.
- `worker_inprocess.py` & `worker.py`:
  - Prefer `read_frame_with_metadata` / `read_frame_identified` in all modes; if `camera_seq is not None` and `(stream_generation, camera_seq) == self._last_camera_identity`, skip processing (`continue`), keeping backward compatibility for legacy mock cameras returning `camera_seq=None`.
  - In `worker_inprocess.py._reference_check`: track `self._last_ref_sim = sim`; when `self._reference_source is None`, do NOT increment conflict evidence or set `_ref_conflict_attempted` or `_ref_disputed`. Change `_reference_conflict_attempted: bool` to `_ref_conflict_attempted: set[tuple[int, int]]`.
  - Extract raw unaveraged `raw_warped = warped.copy()` BEFORE `self._averager.add(...)`.
  - Evaluate `detections_to_board_detailed(...)` with `expected_board=self._expected_np`; compute `color_conf_map = extractor.cell_color_confidences(detections, img_w=w, img_h=h)`.
  - Compute `frame_usable` before move detection: `board_detected`, not paused/motion-rejected, and (when `_geometry is not None` in `worker_inprocess.py`) `check_frame_exposure(raw_warped)[0]` is True, and `sync_state not in ("board_lost", "degraded")`.
  - Run `self._sync.update(...)` cleanly before finalizing `ConfirmedMove` (or block move detection if current frame pushes sync to `BOARD_LOST` / `DEGRADED`, while computing `legal_capture_exempt` from current board diff if a single plausible legal capture or `self._expected_np` allows — note: in worker without full `BaseGame`, if `self._move_detector.pending_move` exists and all missing cells are opposite color adjacent/connected to `pending_move` or already known, exempt or defer `BOARD_LOST`? Wait: check Task 3 `SyncStateMachine` — even better, `physical_play_orchestrator` / server passes `captured_cells` OR worker exempts when `self._expected_np` has a connected opposite-color group at 0 liberties after placing `pending_move`! Add a small pure-NumPy helper `candidate_capture_exempt_cells(expected_np, observed_board, candidate_cells)` in `move_detector.py` or `sync.py` so both workers can exempt legitimate large-group captures before `SyncStateMachine.update`!).
  - Pass `expected_color=self._expected_color`, `unvoted_veto_cells=...`, `spill_cells=...` to `detect_new_move(...)`.
  - When `self._move_detector.conflict_candidates` becomes non-empty (or candidate set changes), mint `conflict_id = uuid.uuid4().hex` and emit `move_conflict` event with `conflict_id`, `candidates`, `color`, `expected_node_id`, `binding_epoch`, `expected_revision`, `observation_seq`.
  - When `move_result` confirms `(row, col, color)` in `_game_active`:
    - Check exact color confidence from `assignments[(row, col)]` + `PendingConfidencePeak.gate_confidence(row, col, ..., color=color)`; verify `is_spilled is False` and `offset <= 0.30`.
    - Check 5×5 neighborhood ZNCC (`self._last_ref_sim`) around `(row, col)` on cells where `_expected_np[nr, nc] == EMPTY` and `(nr, nc) != (row, col)` and `(nr, nc)` has no stone in `observed_board` and `(nr, nc)` not in `self._lit_points`: if `>= 2` cells have `isnan(sim[nr, nc]) or sim[nr, nc] < REFERENCE_ZNCC`, route to `ambiguous_stone` (`reason="neighborhood_changed"`).
    - When `self._averager.n > 1` and (`offset > 0.22` or `self._recently_occluded` or `self._ref_disputed[row, col]` or `conf < 0.85`): run unaveraged single-frame witness `_witness_cell_unaveraged(raw_warped, row, col, color, min_conf=self._add_threshold)` (skip only if `_detector` is a stub/test double without real image sensitivity? Wait: `_witness_cell_unaveraged` runs `self._detector.detect(enhance_for_inference(raw_warped.copy(), self._enhance_mode))` — works with any mock `_detector` too! Wait: be careful if a test mocks `detect.side_effect = [...]` with exact frame count! So only run `_witness_cell_unaveraged` on `raw_warped` when `not np.array_equal(raw_warped, pre_enhance_avg)` i.e., `len(getattr(self._averager, '_frames', ())) > 1` or when `self._averager.n > 1 and len(...) > 1`, OR even simpler: reuse `_detector.detect` ONLY when `raw_warped is not None and len(getattr(self._averager, '_frames', ())) > 1`, and keep mock tests with `frame_average=1` untouched! Document this cleanly!).
    - Check `claimed = self._sync.claim_confirmed_move(confirmed, observed_board)`; if `not claimed`: log warning and DO NOT emit or `force_sync`.
  - On `SET_EXPECTED_BOARD`: store `self._expected_node_id`, `self._expected_color = (1 if expected_player == "B" else 2 if expected_player == "W" else None)`; whenever `expected_node_id` or `revision` changed, call `self._move_detector.clear_candidates()`, `self._conf_peak.observe(None, {})`, and clear active conflict.
  - Handle `CommandType.RESAMPLE_CONFLICT`: reset averager, `_prev_observed_board`, `_move_detector.clear_candidates()`, `_conf_peak.observe(None, {})`, and active conflict id.
  - Keep a 10-frame diagnostic ring buffer (`collections.deque(maxlen=10)`) recording `(observation_seq, stream_generation, frame_seq, exposure_ok, motion_still, delta_count, pending_move)` and emit structured diagnostic info on `move_confirmed`, `move_conflict`, `ambiguous_stone`, `illegal_change`, `board_lost`.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --no-sync pytest tests/test_vision/test_worker_safety.py tests/test_vision/test_reference_frame.py tests/test_vision/test_gating.py tests/test_vision/test_worker_commands.py tests/test_vision/test_service_event_routing.py tests/test_vision/test_service_monitor.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
uv run --no-sync black -l 120 katrain/vision/ipc.py katrain/vision/gating.py katrain/vision/worker_inprocess.py katrain/vision/worker.py katrain/vision/service.py katrain/web/core/physical_play_orchestrator.py tests/test_vision/test_worker_safety.py tests/test_vision/test_reference_frame.py tests/test_vision/test_gating.py tests/test_vision/test_worker_commands.py
git add katrain/vision/ipc.py katrain/vision/gating.py katrain/vision/worker_inprocess.py katrain/vision/worker.py katrain/vision/service.py katrain/web/core/physical_play_orchestrator.py tests/test_vision/test_worker_safety.py tests/test_vision/test_reference_frame.py tests/test_vision/test_gating.py tests/test_vision/test_worker_commands.py
git commit -m "fix(vision): deduplicate camera frames, fix refcheck lock, and gate worker confirmations"
```

---

### Task 5: 平台网关原子预留、通用真人防重发、Fail-Closed 轮询与统一人工复核入口

**Files:**
- Modify: `katrain/web/platforms/gateway.py:169-478`
- Modify: `katrain/web/models.py:6-30`
- Modify: `katrain/web/server.py:1629-1745,5531-5942`
- Modify: `katrain/web/api/v1/endpoints/vision.py:200-215,500-622`
- Modify: `katrain/web/core/local_confirmation.py:250-298`
- Test: `tests/platforms/test_gateway.py`, `tests/platforms/test_engine_gateway.py`, `tests/test_vision_move_poller.py`, `tests/test_vision_api.py`, `tests/test_vision/test_local_confirmation_window.py`

**Interfaces:**
- Consumes: Task 3 (`validate_physical_parent_board`), Task 4 (`get_board_observation_details`, `ConfirmedMove.expected_node_id`, `resample_conflict`).
- Produces:
  - `PlatformCommandGateway.play_move(self, session_id: str, col: int, row: int, user_id: int, *, expected_node_id: int | None = None, expected_color: str | None = None) -> dict` (and `pass_move` with same optional kwargs).
  - `MoveRequest` in `katrain/web/models.py` optional fields: `expected_node_id: Optional[int] = None`, `expected_color: Optional[Literal["B", "W"]] = None`, `source: Optional[str] = None`, `binding_epoch: Optional[int] = None`, `expected_revision: Optional[int] = None`, `observation_seq: Optional[int] = None`, `conflict_id: Optional[str] = None`.
  - `POST /api/v1/vision/review/confirm` & `POST /api/v1/vision/review/resample` in `katrain/web/api/v1/endpoints/vision.py`.
  - `GET /api/v1/vision/detected-board` includes `observation_seq`, `camera_stream_generation`, `camera_frame_seq`, `camera_frame_ts`, `frame_usable`.
  - Shared server entry `submit_physical_review_move(app, session_id, coords, *, expected_node_id, expected_color, source, user_id, binding_epoch, expected_revision, observation_seq, conflict_id)` in `katrain/web/server.py`.

- [ ] **Step 1: Write failing tests across `tests/platforms/test_gateway.py`, `tests/platforms/test_engine_gateway.py`, `tests/test_vision_move_poller.py`, `tests/test_vision_api.py`, `tests/test_vision/test_local_confirmation_window.py`**

Key tests:
1. `test_engine_gateway_atomic_pending_blocks_concurrent_play_move` & `test_engine_gateway_rejects_stale_expected_node_or_wrong_expected_color`.
2. `test_ogs_gateway_rejects_stale_expected_node_or_wrong_expected_color`.
3. `test_generic_platform_timeout_keeps_pending_and_sets_needs_resync_preventing_duplicate_send`.
4. `test_poller_fails_closed_when_observation_unusable_or_wrong_color_or_parent_invalid_on_platform_game`.
5. `test_review_confirm_shares_physical_guard_rejecting_stale_node_uncaught_up_or_missing_stone`.
6. `test_detected_board_exposes_camera_frame_metadata`.
7. `test_local_confirmation_allows_rapid_black_white_one_move_at_a_time_when_legal`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --no-sync pytest tests/platforms/test_gateway.py tests/platforms/test_engine_gateway.py tests/test_vision_move_poller.py tests/test_vision_api.py tests/test_vision/test_local_confirmation_window.py -k "atomic_pending or stale_expected_node or generic_platform_timeout or fails_closed or review_confirm or camera_frame_metadata or rapid_black_white" -v`
Expected: FAIL.

- [ ] **Step 3: Implement gateway atomic reservation, generic human platform safety, shared server guard, review endpoints, and local confirmation rapid-2-stone handling**

- Ensure lock order `with session.lock:` THEN (when needed) `with getattr(session.katrain, "ai_ladder_commit_lock", nullcontext()):` everywhere we touch both locks.
- In `gateway.py`:
  - Inside `with session.lock:` in `_play_engine_turn`, `_play_ogs_action`, and generic platform `play_move`/`pass_move`: re-check `ctx.is_pending`, `ctx.needs_resync`, `expected_node_id` (if given: `id(game.current_node) == expected_node_id`), `expected_color` (if given: `== next_player`), and `next_player == ctx.my_color`; run `_check_move_legal`; set `ctx.set_pending(...)` INSIDE the lock before awaiting network!
  - In generic platform `play_move` (`gateway.py:184-206`): on exception or `not success`, try `adapter.fetch_game_snapshot(ctx.remote_game_id)` once if available to reconcile; if not demonstrably safe/rejected without landing, set `ctx.needs_resync = True` and keep pending (`reason="uncertain_submission"`), never `ctx.clear_pending()`! On `success`, re-verify `_submitted_position_status == "live"` inside `with session.lock:` before calling `self._local_play(...)` and `ctx.clear_pending()`.
- In `server.py`:
  - Implement shared `_validate_physical_submission(app, vision, session_id, session, row, col, color, *, expected_node_id, expected_color, fail_closed, binding_epoch=None, expected_revision=None)`:
    - Checks vision binding/epoch/revision when applicable;
    - Calls `vision.get_board_observation_details()` (or `get_board_observation()` fallback for mock visions); on `fail_closed=True` (all platform/engine/ranked games), exception/unreadable/`frame_usable is False`/`observed[row, col] != color` -> reject! On `observed[row, col] == color`, verify `validate_physical_parent_board(...)` under `session.lock` (`allow_opposite_extra` False for platform/engine/ranked, True for local free 2-player);
    - Checks `physical_play.board_caught_up` for platform/engine/pvp_lobby games (`fail_closed` blocks when `not caught_up`).
  - Update `_submit_confirmed_move` to pass `expected_node_id` & `expected_color=move_player` to `gateway.play_move(...)`, fail closed on L0a/L0b errors for platform/engine/ranked games, and NOT `_rearm_detection()` when `e.reason in ("pending", "uncertain_submission")`.
  - Update `/api/move` to invoke `_validate_physical_submission` whenever `request.source` starts with `"vision_"` or `request.expected_node_id is not None`.
  - Implement `submit_physical_review_move(...)` for `/api/v1/vision/review/confirm`.
- In `katrain/web/api/v1/endpoints/vision.py`: add `POST /review/confirm`, `POST /review/resample`, and enrich `GET /detected-board`.
- In `katrain/web/core/local_confirmation.py`: when `len(added) == 2`, check if one is `request.color` and one is opposite color, validate `[move1, move2]` sequentially via `trial_board`, check captures against first move, and allow confirming `request.color` if `obs.candidate` matches it.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --no-sync pytest tests/platforms/test_gateway.py tests/platforms/test_engine_gateway.py tests/test_vision_move_poller.py tests/test_vision_api.py tests/test_vision/test_local_confirmation_window.py -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
uv run --no-sync black -l 120 katrain/web/platforms/gateway.py katrain/web/models.py katrain/web/server.py katrain/web/api/v1/endpoints/vision.py katrain/web/core/local_confirmation.py tests/platforms/test_gateway.py tests/platforms/test_engine_gateway.py tests/test_vision_move_poller.py tests/test_vision_api.py tests/test_vision/test_local_confirmation_window.py
git add katrain/web/platforms/gateway.py katrain/web/models.py katrain/web/server.py katrain/web/api/v1/endpoints/vision.py katrain/web/core/local_confirmation.py tests/platforms/test_gateway.py tests/platforms/test_engine_gateway.py tests/test_vision_move_poller.py tests/test_vision_api.py tests/test_vision/test_local_confirmation_window.py
git commit -m "fix(gateway,server): enforce atomic platform reservation, fail-closed checks, and unified review confirm"
```

---

### Task 6: 前端冲突点选交互、旧弹窗节点失效清除与统一重读/退出出口

**Files:**
- Modify: `katrain/web/ui/src/kiosk/hooks/useVisionSync.ts:7-24`
- Modify: `katrain/web/ui/src/kiosk/components/vision/visionRecovery.ts:1-182`
- Modify: `katrain/web/ui/src/api.ts:845-905`
- Create: `katrain/web/ui/src/kiosk/components/physical/MoveConflictDialog.tsx`
- Modify: `katrain/web/ui/src/kiosk/components/physical/AmbiguousMoveCard.tsx`
- Modify: `katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.tsx`
- Test: `katrain/web/ui/src/kiosk/components/vision/visionRecovery.test.ts`, `katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.test.tsx`, `katrain/web/ui/src/kiosk/pages/GamePage.test.tsx`

**Interfaces:**
- Consumes: Task 4 (`move_conflict` WS event payload), Task 5 (`POST /api/v1/vision/review/confirm`, `POST /api/v1/vision/review/resample`).
- Produces:
  - `SyncEventType` includes `'move_conflict'`.
  - `BlockingRecovery` includes `{ kind: 'conflict'; conflictId: string; color: number; candidates: Array<[number, number]>; expectedNodeId?: number | null; bindingEpoch?: number; expectedRevision?: number; observationSeq?: number }`.
  - `API.visionConfirmReviewMove(payload)` & `API.visionResampleReview()`.
  - `MoveConflictDialog`: candidate buttons showing color + GTP label, no default selection, confirm disabled until user picks one, Resample & Exit Game actions.
  - `AmbiguousMoveCard`: optional `onResample`, `onExit`, `pending`, `error` props.

- [ ] **Step 1: Write failing tests in `visionRecovery.test.ts`, `VisionSyncOverlay.test.tsx`, and `GamePage.test.tsx`**

Test:
1. `node_advanced` clears stale `stone`, `conflict`, and single-extra `mismatch` blocking dialogs.
2. `move_conflict` enters `conflict` blocking state, is NOT dismissed by same-revision `synced`/`move_pending`/`illegal_change`, and clears on `node_advanced` or binding change.
3. `MoveConflictDialog` has NO default selected candidate, enables Confirm only after clicking a candidate, disables double submit while pending, calls `API.visionConfirmReviewMove` with exact metadata (`expected_node_id`, `expected_color`, `conflict_id`, `source: 'vision_conflict_select'`), preserves actionable state on error, and offers Resample + Exit.
4. `handleAmbiguousConfirm` and `handleAdoptObserved` call `API.visionConfirmReviewMove` (instead of bare `API.playMove`) when `currentNodeId != null`, and `AmbiguousMoveCard` exposes Resample & Exit when wired.

- [ ] **Step 2: Run frontend tests to verify they fail**

Run: `cd katrain/web/ui && npx vitest run src/kiosk/components/vision/visionRecovery.test.ts src/kiosk/components/vision/VisionSyncOverlay.test.tsx`
Expected: FAIL.

- [ ] **Step 3: Implement frontend conflict dialog, recovery reducer fixes, API methods, and overlay wiring**

- Keep `visionRecovery.ts` `node_advanced` cleanups deterministic: clear `pending`, clear `blocking` if `kind === 'stone' || kind === 'conflict'` (or `kind === 'mismatch' && blocking.positions.length > 0 && blocking.missing.length === 0`).
- In `VisionSyncOverlay.tsx`, keep selected candidate in local state reset whenever `conflictId` / `currentNodeId` / `bindingKey` changes; render `MoveConflictDialog` when `!exitConfirmationOpen && recovery.blocking?.kind === 'conflict'`; highlight all conflict candidates via `onAttentionChange`.
- Keep existing `BoardMismatchDialog` exit button and `GamePage` tests passing intact.

- [ ] **Step 4: Run frontend tests + typecheck + build**

Run: `cd katrain/web/ui && npx vitest run src/kiosk/components/vision/visionRecovery.test.ts src/kiosk/components/vision/VisionSyncOverlay.test.tsx src/kiosk/hooks/useVisionSync.test.tsx src/kiosk/pages/GamePage.test.tsx && npx tsc --noEmit && npm run build:kiosk-2d`
Expected: PASS, 0 TS errors, clean Vite build.

- [ ] **Step 5: Commit**

```bash
git add katrain/web/ui/src/kiosk/hooks/useVisionSync.ts katrain/web/ui/src/kiosk/components/vision/visionRecovery.ts katrain/web/ui/src/api.ts katrain/web/ui/src/kiosk/components/physical/MoveConflictDialog.tsx katrain/web/ui/src/kiosk/components/physical/AmbiguousMoveCard.tsx katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.tsx katrain/web/ui/src/kiosk/components/vision/visionRecovery.test.ts katrain/web/ui/src/kiosk/components/vision/VisionSyncOverlay.test.tsx katrain/web/ui/src/kiosk/pages/GamePage.test.tsx
git commit -m "fix(ui): add move conflict selector, clear stale blocking modals on node advance, and unify review confirm"
```

---

### Task 7: 端到端发布安全验收回归套件（分指标计数 + 真实规则回放）

**Files:**
- Create: `tests/test_physical_move_safety_acceptance.py`

**Interfaces:**
- Consumes: Tasks 1–6 end-to-end (`InProcessAdapter`, `VisionService`, `SyncStateMachine`, `PlatformCommandGateway`, `LocalConfirmationController`, `server._submit_confirmed_move`, `submit_physical_review_move`).

- [ ] **Step 1: Write `tests/test_physical_move_safety_acceptance.py` covering all 7 acceptance scenarios with separated metric counters (`wrong_history_sends`, `stateful_duplicate_sends`, `logical_submits`, `local_game_moves`)**

Test functions:
1. `test_e11_o17_incident_zero_wrong_history_sends`
2. `test_e5_f3_handover_zero_wrong_history_sends`
3. `test_empty_center_hover_duplicate_frames_bad_exposure_spill_never_auto_submit`
4. `test_legal_captures_all_three_removal_states_and_ko_recapture`
5. `test_platform_delivery_semantics_golaxy_retry_vs_ogs_echo_vs_human_timeout`
6. `test_local_rapid_black_white_vs_golaxy_early_opposite_and_wrong_color_lamp`
7. `test_concurrency_stale_modal_same_color_parent_switch_and_claim_failure`

- [ ] **Step 2: Run `tests/test_physical_move_safety_acceptance.py` (RED or GREEN check after wiring real classes; verify every assertion exercises real production paths, no vacuous mocks)**

- [ ] **Step 3: Run full targeted Python + evidence + Frontend verification suite**

Run:
1. `uv run --no-sync pytest tests/test_physical_move_safety_acceptance.py tests/test_move_validation.py tests/test_vision/test_board_state.py tests/test_vision/test_move_detector.py tests/test_vision/test_sync.py tests/test_vision/test_reference_frame.py tests/test_vision/test_gating.py tests/test_vision/test_worker_commands.py tests/test_vision/test_worker_safety.py tests/test_vision/test_local_confirmation_window.py tests/test_physical_play.py tests/test_vision_move_poller.py tests/test_vision_api.py tests/platforms/test_gateway.py tests/platforms/test_engine_gateway.py -q`
2. `PYTHONPATH="$PWD" uv run --no-sync python /Users/fan/.gemini/antigravity-cli/brain/e553def7-a271-4072-809f-fd32c73e11ae/scratch/review_pkg/evidence/check_board.py`
3. `cd katrain/web/ui && npx vitest run src/kiosk/components/vision/ src/kiosk/hooks/useVisionSync.test.tsx src/kiosk/pages/GamePage.test.tsx && npx tsc --noEmit && npm run build:kiosk-2d`

- [ ] **Step 4: Commit**

```bash
uv run --no-sync black -l 120 tests/test_physical_move_safety_acceptance.py
git add tests/test_physical_move_safety_acceptance.py
git commit -m "test(vision,gateway): add RK3562 physical move safety acceptance suite"
```
