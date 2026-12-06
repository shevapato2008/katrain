# Kifu Search Blue-Green Dual-Index Atomic Switch Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Eliminate the 1–3 minute `503 search_unavailable` outage during Go `kifu-search` updates on `home-ubuntu` (TEST) and `ucloud-v100` (PROD) by converting `search_sync`, `search_es`, `scripts/kifu_search_index.py`, and reader visibility reconciliation into a true zero-downtime blue-green dual-index atomic switch.

**Architecture:** Under the existing PostgreSQL session advisory locks (`720220261002`, `720220261003`) in `name_batch._locked_write`, `search_sync.begin_sync` verifies live `green` (`kifu-search` alias) is writable, reconciles any unaliased candidate indices before mutating PG, clones `green` into a new `blue` index (`kifu-search-<timestamp>-<hex>`) via ES `_clone` (preserving `number_of_replicas: 0`, resetting `refresh_interval: "-1"` and `blocks.write: None` on `blue`, and always restoring `blocks.write: None` on `green` in `finally`), and writes `status="pending"` (`epoch = green.epoch + 1`) onto **blue only** while **green** stays untouched (`status="ready"`, `epoch = green.epoch`). After PG commit, projection, bulk indexing, refresh restoration, and strict verification (full `sync-state`, `_source`/delete verification via `mget` across changed actions, and PG vs ES album/visible counts), `finish_sync` records completion metadata (`diagnostics.activated_at`, `diagnostics.retired_from`) on `blue`, marks `blue` `status="ready"`, atomically swaps alias `kifu-search` (`remove` green `must_exist: true` + `add` blue in one `POST /_aliases` call, checking alias state on transient timeout), clears manual import sidecar completion only after swap, and prunes obsolete older `kifu-search-*` indices **after PG advisory locks are released** (retaining `retain_previous=1` by default and honoring `drain_seconds` age since successor activation). On the read path (`kifu.py:read_album_page_elasticsearch`), if a page served from stale `green` encounters newly hidden/deleted PG albums between PG commit and `activate(blue)`, bounded visibility reconciliation (`<= 2` retries checking alias switch first, else filtering confirmed stale IDs with `must_not`) preserves current PG visibility, full pages, totals, previews, and HTTP 200.

**Tech Stack:** FastAPI, SQLAlchemy, PostgreSQL/SQLite, httpx (sync writer + async reader), Elasticsearch 9.5.5 REST API (`_clone`, `_aliases`, `_recovery`, `_count`, `_bulk`, `_mget`, `_search`, `_refresh`), pytest + pytest-asyncio.

**Spec:** Derived from Deep Audit of `katrain/web/kifu/{search_sync,search_es,search_projection,name_batch}.py`, `katrain/web/api/v1/endpoints/kifu.py`, `scripts/kifu_search_index.py`, `deploy/elasticsearch/roles.json`, and live TEST/PROD ES inspection + Round 1 adversarial reviews.

## Global Constraints

- **Reader availability across writes, swaps, and enrichment:**
  - `kifu_search_ready` and `read_album_page_elasticsearch` return HTTP 200 across PG commit, projection, bulk indexing, verification, and across `POST /_aliases` for additive/name/event writes AND visibility-hiding transitions: `duplicate_ids_sha256`-verified generations + `public_player_id` rechecks preserve shared pre-offset `duplicate_of_id` hiding and public-player revocation across all pages without 503s (while unindexed `list_hidden_reason`, physical `DELETE`, row restorations (`duplicate_of_id -> None`), and legacy pre-digest generations avoid 503s and never return hidden/deleted PG rows via bounded visibility reconciliation (`max_visibility_retries=2`), with multi-page totals converging atomically at `activate(blue)`), plus bounded pruned-index restart (`max_pruned_restarts=1`) on `404` when the alias has already switched. Fails closed with `503` only on genuine ES errors, catastrophic >2-retry drift, repeated `404` after restart, or mid-request live epoch mismatch.
- **Strict ES mapping compatibility (`dynamic: "strict"`):** `INDEX_MAPPING` in `search_es.py` uses `"dynamic": "strict"`. All new blue-green `sync-state` metadata (`source_index`, `source_epoch`, `source_album_count`, `source_visible_count`, `pg_synced_before`, `retired_from`, `activated_at`, `verification`, `completed_operation_type`, `completed_operation_ref`, `build_kind`, `build_catalog_watermark`) MUST live strictly inside `diagnostics` (`{"type": "object", "enabled": False}`), never as top-level `sync-state` fields. Non-blue-green fields in `green`'s `diagnostics` (e.g., `language_probe`) are preserved cleanly.
- **Least-privilege ES credentials & client-side prefix isolation:**
  - `role="read"` (`KIFU_ES_READ_API_KEY`) stays strictly read-only (`GET`, `HEAD`, `POST /_search`, `POST /_mget`) and raises `SearchUnavailable` on all mutations/lifecycle operations.
  - `role="writer"` (`KIFU_ES_WRITER_API_KEY`) uses `"cluster": []` and `"names": ["kifu-search", "kifu-search-*"]` with index-level `"manage"` (`deploy/elasticsearch/roles.json`), granting scoped `_clone`, `_aliases`, `_recovery` (supported in ES 9.5.5 under index `manage` without cluster `monitor`), settings, and index delete ONLY within `kifu-search*`, while keeping zero cluster privileges and zero access to `smartbox-chess-*`, `smartbox-xiangqi-*`, or `.security`.
  - Client-side validation: lifecycle methods (`clone_index`, `create_index`, `delete_index`, `activate`, `update_settings`, `ensure_writable`, `index_settings`) require explicit concrete indices matching `index != index_alias and index.startswith(f"{index_alias}-")`. Data methods (`put_document`, `delete_document`, `bulk`, `refresh`, `count_documents`) default `index=None` to `index_alias` (preserving existing unit tests) while validating non-`None` `index` and any per-action `_index` against managed indices (rejecting foreign indices). `list_indices(prefix=...)` validates non-`None` prefix against `f"{index_alias}-*"` and appends `*` safely.
- **Timeouts & Server/Client Budget Separation:** `role="read"` keeps `timeout_seconds=3.0`. `role="writer"`/`"admin"` lifecycle & bulk calls use `writer_timeout_seconds` (`KIFU_ES_WRITER_TIMEOUT_SECONDS`, default `"45.0"`, `0 < x <= 120`). `_server_timeout_arg` dynamically caps ES server `timeout` + `master_timeout` (`wait_ms = max(1, min(20000, int(client_timeout * 350)))`, so `timeout + master_timeout <= 0.7 * client_timeout`, e.g. `15750ms + 15750ms <= 31.5s < 45s`, `20000ms + 20000ms <= 40s < 120s`, and `35ms + 35ms = 70ms <= 70ms` at `0.1s`) for both `clone_index` and `activate`, preventing client timeouts from racing server waits regardless of override value.
- **Single-writer lock ordering & serialized post-drain prune:** PG commits BEFORE projection (`name_batch._locked_write`: `begin_sync -> yield conn -> conn.commit() -> finish_sync`). PG table locks release on `conn.commit()`; session advisory locks stay held through `activate(blue)`. Any `drain_seconds` sleep runs AFTER releasing PG advisory locks; then final alias/recovery re-check + `delete_index` acquires a brief short-timeout maintenance lock (`_locked_write(engine, lock_timeout_ms=2000, _search_maintenance=True)`) with zero sleep inside so pruning can never delete an index concurrently activated by `do_activate --replace`.
- **Disk watermark safety:** Retain `KIFU_ES_RETAIN_PREVIOUS_INDICES` (default `"1"`) retired indices, enforce minimum `KIFU_ES_INDEX_DRAIN_SECONDS` (default `"10.0"`) age since actual swap-confirmed retirement (`just_retired_at` or successor `activated_at`), and delete older retired `kifu-search-*` indices safely.

---

### Task 1: ES Client Blue-Green Lifecycle Primitives, Writer Scope, & Test Coverage

**Files:**
- Modify: `deploy/elasticsearch/roles.json`, `deploy/elasticsearch/README.md`
- Modify: `katrain/web/kifu/search_es.py:1-5,249-563`
- Modify: `tests/web_ui/test_kifu_search_es.py`

**Interfaces:**
- Produces on `SearchSettings`: `writer_timeout_seconds: float = 45.0` (parsed from `KIFU_ES_WRITER_TIMEOUT_SECONDS`, `0 < x <= 120`).
- Produces on `ElasticsearchClient`:
  - `resolve_aliases(self, alias=None) -> list[str]` (returns sorted concrete index names for alias, or `[]` on 404; uses `_lifecycle_timeout()` for writer/admin)
  - `list_indices(self, *, prefix=None) -> dict[str, dict]` (`_writer_or_admin()`, validates `prefix` inside `f"{index_alias}-*"`, calls `GET /{managed_prefix}*?features=aliases,settings&allow_no_indices=true`, handling `{}` / 404 as `{}`)
  - `index_settings(self, index) -> dict` (`_writer_or_admin()` + `_validate_managed_index(index)`, `GET /{index}/_settings`)
  - `ensure_writable(self, index) -> bool` (`_writer_or_admin()` + `_validate_managed_index(index)`: inspects `_settings` checking both `True` and `"true"` for `blocks.write`; raises `SearchUnavailable` if `read_only` / `read_only_allow_delete` watermark blocks exist; clears `blocks.write: None` if blocked and returns `True` iff cleared, `False` if already writable)
  - `clone_index(self, source, target, *, settings=None) -> dict` (`_writer_or_admin()`, validates `source != target` and both managed; verifies `target` absent via `GET /{target}/_alias` expecting 404 BEFORE locking `source` — never `HEAD`; sets `{"index.blocks.write": True}` on `source`; runs `POST /{source}/_clone/{target}` with `params={"wait_for_active_shards": "1", "timeout": f"{wait_s}s", "master_timeout": f"{wait_s}s"}` (`wait_s = max(1, int(min(20, timeout * 0.4)))`) and settings `{"index.number_of_replicas": 0, "index.blocks.write": None, "index.refresh_interval": "-1", **(settings or {})}` using `_lifecycle_timeout()`; sets `error.created_index = target` if partially created/acknowledged OR if `_clone` succeeded and `finally` restore fails; ALWAYS restores `blocks.write: None` on `source` inside `finally`)
  - `count_documents(self, query, *, index=None) -> int` (`POST /{target}/_count` with `{"query": query}`, checks `_shards.failed == 0` and `_shards.successful >= 1`)
  - `activate(self, index, *, previous=None) -> dict` (`_writer_or_admin()`, `_validate_managed_index(index)`; resolves current alias targets via `resolve_aliases()` and validates every current target with `_index()` + managed prefix check; if `previous is not None`, requires `current == [previous]` else raises `SearchUnavailable`; removes all current targets with `"must_exist": True` + adds `index` in a single `POST /_aliases` call)
  - `create_index(self, index) -> dict` (`_writer_or_admin()`, `_validate_managed_index(index)`, `_lifecycle_timeout()`)
  - `delete_index(self, index) -> dict` (`_writer_or_admin()`, `_validate_managed_index(index)`, verifies `GET /{index}/_alias` unaliased; checks `GET /{index}/_recovery` with `_lifecycle_timeout()`: permits HTTP 200 `{}` or `shards == []` unassigned broken orphans, raises `SearchUnavailable` on 404/transport error or `any(s.get("stage") != "DONE" for s in recovery.get(index, {}).get("shards", []))`; runs `/_tasks` ONLY when `role == "admin"`; calls `DELETE /{index}` with `_lifecycle_timeout()`)
  - `update_settings(self, settings, *, index=None) -> dict` (`_writer_or_admin()`, explicitly rejects `index is None` or non-managed index, calls `PUT /{index}/_settings` with `_lifecycle_timeout()`)
  - Enforce `_lifecycle_timeout()` and foreign-index validation in `put_document`, `delete_document`, `bulk`, `refresh`, `count_documents`.

- [ ] **Step 1: Write failing tests in `tests/web_ui/test_kifu_search_es.py`**

Add tests for:
1. `test_roles_manifest_grants_writer_scoped_index_lifecycle_without_cluster` (verifies `roles.json` `cluster == []`, managed names `["kifu-search", "kifu-search-*"]`, `kifu_search_writer` has `create_index`/`delete_index`/`manage`, `kifu_search_read` unchanged).
2. `test_read_client_remains_blocked_from_index_lifecycle_methods` (all mutating & lifecycle methods raise `SearchUnavailable`).
3. `test_writer_lifecycle_and_data_methods_reject_foreign_or_invalid_targets` (rejects `kifu-search` alias or foreign `smartbox-chess-*` on `clone_index`, `create_index`, `activate`, `delete_index`, `update_settings(..., index=None)`, `ensure_writable`, `list_indices(prefix="smartbox-chess-")`, and `bulk` with foreign `_index`, while allowing `bulk`/`put_document(..., index=None)` to default to `index_alias`).
4. `test_writer_clone_index_sets_preserves_replicas_and_always_clears_write_block` (verifies `GET /{target}/_alias` 404 check, `PUT /{source}/_settings` `blocks.write=True`, `POST /_clone` params & replica=0 + refresh=-1 settings + `_lifecycle_timeout()`, `finally` restore `blocks.write=None`, failure when target already exists, `shards_acknowledged=False` sets `error.created_index`, and `source == target` rejection).
5. `test_writer_ensure_writable_handles_string_and_bool_blocks_and_flood_readonly` (handles both `"true"` and `True`, leaves `read_only_allow_delete` unmasked with `SearchUnavailable`).
6. `test_writer_atomic_activate_and_previous_guard` (single `POST /_aliases` with `must_exist=True`, bootstrap without remove when empty, `SearchUnavailable` if alias shifted away from `previous`).
7. `test_writer_delete_index_checks_alias_and_recovery_without_cluster_tasks` (skips `/_tasks` for writer, checks `/_tasks` for admin, rejects `stage != "DONE"`, 404, or non-empty alias, allows empty unassigned `shards: []` cleanup).
8. `test_writer_timeout_settings_validation_and_propagation` (rejects `<= 0` or `> 120`, propagates `45.0s` default to writer lifecycle/bulk calls while keeping `read` at `3.0s`).

- [ ] **Step 2: Run `tests/web_ui/test_kifu_search_es.py` to confirm new tests fail**

Run: `.venv/bin/pytest tests/web_ui/test_kifu_search_es.py -q`

- [ ] **Step 3: Implement `deploy/elasticsearch/roles.json`, `README.md`, and `katrain/web/kifu/search_es.py`**

Implement all interfaces accurately, run `.venv/bin/pytest tests/web_ui/test_kifu_search_es.py -q` to verify green, and commit.

```bash
git add deploy/elasticsearch/roles.json deploy/elasticsearch/README.md katrain/web/kifu/search_es.py tests/web_ui/test_kifu_search_es.py
git commit -m "feat(kifu-search): add scoped writer blue-green ES lifecycle primitives"
```

---

### Task 2: Blue-Green Sync Protocol, Verification Gate, Lineage Recovery, & Post-Lock Pruning in `search_sync.py` & `name_batch.py`

**Files:**
- Modify: `katrain/web/kifu/search_sync.py`
- Modify: `katrain/web/kifu/name_batch.py:229-287` (call `search_sync.prune_after_sync(prune_context)` in `finally` AFTER `pg_advisory_unlock`!)
- Modify: `tests/web_ui/test_kifu_search_publication.py`

**Interfaces:**
- `SyncToken(client, state, scope, source_index="", pg_album_count_before=None, source_album_count=None, source_visible_count=None, prune_context=None)`
- `begin_sync(conn, operation_type, operation_ref) -> SyncToken | None`
- `finish_sync(conn, token) -> None` (executes projection, bulk, verification, marks `blue` `ready` with `diagnostics.retired_from = green` and `completed_operation_type`/`completed_operation_ref`, swaps alias via `_activate_and_confirm` checking `resolve_aliases()` on BOTH transient transport errors AND unacknowledged alias responses, updates `activated_at = time.time()` best-effort post-swap on `blue`, runs `_summarize_manual` idempotently ONLY after confirmed activation and without wrapping post-swap summary failures as `SearchIndexPending`, attaches `prune_context` carrying `(active_index, just_retired, just_retired_at)` or runs `prune_after_sync` directly if invoked outside `_locked_write`)
- `cancel_sync(token) -> None` (if blue-green: restores `source_index` writable, deletes `target_index`, leaves live `green` untouched, runs `_summarize_manual` if `manual_import`; if in-place legacy token: marks `ready` on `target_index`)
- `recover_pending(engine) -> dict` (executes `_reconcile_unaliased_candidates` AND idempotent post-swap `manual_import` finalization on active `green` if `diagnostics.get("completed_operation_type") == "manual_import"` inside `_locked_write(_search_maintenance=True)`, captures `prune_context`, then runs `prune_after_sync(prune_context, engine=engine)` AFTER `_locked_write` exits)
- `prune_after_sync(prune_context, *, client=None, engine=None) -> list[str]` (reads `KIFU_ES_RETAIN_PREVIOUS_INDICES` default `"1"`, `KIFU_ES_INDEX_DRAIN_SECONDS` default `"10.0"`; lists all managed indices via `GET /{prefix}*?features=aliases,settings&allow_no_indices=true`; pins `active_index` at position 0 and ignores any unactivated newer `cli_build` candidate created after `active_index`; collects unaliased retired `ready` indices `idx != active_index`, ranks by `(effective_activated_sec, creation_date_ms, epoch, idx)` descending where `effective_activated_sec = diag["activated_at"]` else `creation_date_ms / 1000.0`; resolves each candidate's retirement time using `just_retired_at` for `just_retired` or immediate successor's `diagnostics.activated_at` (conservative fallback `now` if missing on successor so pre-upgrade orphans drain safely once); keeps top `retain_previous`; sleeps any remaining `(drain_seconds - age)` **outside PG locks**, then acquires brief lock (`_locked_write(engine, lock_timeout_ms=2000, _search_maintenance=True)` when `engine is not None`), re-checks index is still unaliased/obsolete, and deletes via `delete_index`; wraps config/listing/state/delete errors behind `logger.warning`, never raising `SearchIndexPending` after an already-committed activation)

**Critical Implementation Invariants:**
1. **`pg_synced_before` symmetry:** Capture `(green_album_count, green_visible_count)` and `(pg_total, pg_visible)` in `begin_sync`; `pg_synced_before = (green_album_count == pg_total and green_visible_count == pg_visible)`. Preserve `green["diagnostics"]` keys like `language_probe` cleanly onto `blue` while resetting blue-green fields (`source_index`, `source_epoch`, `source_album_count`, `source_visible_count`, `pg_synced_before`, removing stale `retired_from`/`verification`/`build_kind`/`activated_at`/`completed_operation_*`).
2. **Preserve `conn=None` / single-stage legacy path & timing refs:** When `not token.source_index or token.source_index == token.state["target_index"]` (used by `test_projection_logs_safe_stage_timings_and_keeps_pending_on_failure` and legacy pre-upgrade recovery), `_apply_projection` runs ONLY the 3 logged stages (`projection`, `bulk`, `refresh_ready`) and sets `ready` on `target_index` without calling `_pg_album_counts(conn)` when `conn is None`. In blue-green mode (`token.source_index != target_index`), always restore `refresh_interval="1s"` on `blue` even when `actions == []`, run `_verify_blue_index` inside `"refresh_ready"`, and keep `token.state["operation_ref"]` intact through the end of `"refresh_ready"` so `_stage_timing` logs accurate `operation_ref_sha256`.
3. **Strong `_verify_blue_index(conn, client, token, actions)` with exact drift deltas:**
   - Assert `client.resolve_index() == token.source_index` and `blue` `sync-state` is `"pending"` matching `epoch`, `schema_version`, `strict_mode`.
   - Deduplicate `actions` by `_id` keeping final op; batch `mget(..., index=blue)` in chunks of `500`: every `"index"` doc must return `found is True`, `_index == blue`, **AND `_source == action["_source"]`**; every `"delete"` doc must return `found is False`.
   - Query `blue_albums` and `blue_visible` via `count_documents` (shard-verified).
   - If `pg_synced_before` is True: require `blue_albums == pg_total and blue_visible == pg_visible`.
   - Else (pre-existing drift): query affected `album:<id>` docs ALREADY on **`green`** (`token.source_index`) via chunked `mget` to measure `(old_affected_albums, old_affected_visible)` and compare with new projected album ops `(new_affected_albums, new_affected_visible)`: require exact delta equality `blue_albums == source_album_count - old_affected_albums + new_affected_albums` and `blue_visible == source_visible_count - old_affected_visible + new_affected_visible`.
   - Persist `{"album_count": blue_albums, "visible_count": blue_visible, "verified_action_ids": len(final_ops)}` in `blue.diagnostics["verification"]`.
4. **Atomic pre-swap `ready` -> `_activate_and_confirm` -> post-swap cleanup:**
   - Write `"ready"` (`operation_type=None, operation_ref=None`) on `blue` with `diagnostics.retired_from = green` and `diagnostics.completed_operation_type` / `diagnostics.completed_operation_ref`. Re-read `sync-state` on `blue` to verify `"ready"` and `epoch`.
   - Swap via shared `_activate_and_confirm(client, blue, previous=green)`: calls `client.activate(blue, previous=green)`; on `SearchUnavailable` (either transport timeout OR unacknowledged response), calls `client.resolve_aliases()` — if `[blue]`, confirms success; else re-raises.
   - Stamp `swap_confirmed_at = time.time()`, update `blue.diagnostics["activated_at"] = swap_confirmed_at` best-effort (`try/except`), and ONLY THEN finalize `_summarize_manual` (outside `SearchIndexPending` wrapping so an active `"ready"` cluster never reports pending on sidecar summary error!).
5. **Single-pass lineage-checked `_reconcile_unaliased_candidates` & orphan shard recovery:**
   - Inspect all unaliased indices **once upfront** before modifying any index (`get_document(..., missing=True)` catching 404 AND 503 shard-not-active on broken unassigned clones!).
   - Missing `sync-state` (or 503 unassigned shard clone with empty/absent `_recovery`), `doc_kind != "sync_state"`, `target_index != idx` (aborted `_clone`), or `status == "building"` -> `delete_index(idx)`.
   - `build_kind == "cli_build"`: NEVER block or auto-activate in `_reconcile_unaliased_candidates` (if `creation_date_ms > green_creation_date_ms`, leave for operator `do_activate`; if older, classify as retired for `prune_after_sync`).
   - `status == "pending"` -> check `_operation_outcome(conn, ...)`:
     - `"not_committed"` -> `delete_index(idx)`.
     - `"unknown"` -> `raise SearchIndexPending(...)`.
     - `"committed"` -> verify lineage `diagnostics.source_index == green and diagnostics.source_epoch == green_state["epoch"]` (else raise `SearchIndexPending`); complete `_apply_projection`, swap to `idx`, refresh `(green, green_state)`.
   - `status == "ready"` and `diagnostics.get("source_index") == green and diagnostics.get("source_epoch") == green_state["epoch"]` and `epoch > green_state["epoch"]` -> crash right before alias swap: re-verify `diagnostics["verification"]` (`album_count`, `visible_count` vs live `count_documents` and PG when `pg_synced_before`), run `_activate_and_confirm(client, idx, previous=green)`, finalize `manual_import` sidecar if `diagnostics.get("completed_operation_type") == "manual_import"` and sidecar file still `"pending"`, update `(green, green_state)`.
   - Other unaliased `status == "ready"` indices with `creation_date_ms < green_creation_date_ms` (e.g., pre-rebuild retired indices from an `epoch=0` rebuild) -> classify as retired for `prune_after_sync` (never raise lineage `SearchIndexPending`); if `creation_date_ms >= green_creation_date_ms` and `epoch > green_state["epoch"]` without `cli_build` or matching lineage -> fail closed (`SearchIndexPending`).
   - Also in `recover_pending`: if active `green.diagnostics.get("completed_operation_type") == "manual_import"`, check sidecar file idempotently and complete `_summarize_manual` if still `"pending"`.

- [ ] **Step 1: Upgrade `ES` test double and write comprehensive unit tests in `tests/web_ui/test_kifu_search_publication.py`**

Update `ES` to model a full multi-index ES cluster (`kifu-search` alias -> concrete `kifu-search-test-1`, `indices`, `clone_index`, `activate`, `delete_index`, `list_indices`, `ensure_writable`, `count_documents`, `search`, `mget`, `put_document`, `get_document`, `bulk`, `refresh`, `creation_date`, `diagnostics`, writable `state` getter/setter pointing to active index `sync-state`, `blue_state` helper, `fail_bulk`, `fail_clone`, `fail_activate`, `fail_list_indices`, `fail_verify_delete`). Update all existing tests in `test_kifu_search_publication.py` (`es.state` remains `"ready"` on green while candidate `es.blue_state` tracks pending/failures, and synthetic `_project_actions` returns valid `"doc_kind": "album"` docs) and add tests covering:
1. `test_blue_green_keeps_green_ready_throughout_pg_and_projection_then_swaps_atomically` (also checks `pg_synced_before` counts, exact `_source` verification, `mget > 500` batching, and `retain_previous=1`).
2. `test_verification_failure_on_source_mismatch_missing_delete_or_visible_drift_aborts_swap` (checks `_source != want` rejection, deleted doc still present rejection, `pg_synced_before` checks BOTH `album_count` AND `visible_count`, and drift-branch visibility checks).
3. `test_activate_transient_timeout_checks_alias_before_failing_and_post_lock_prune_runs_after_unlock` (tests `activate` ambiguous response when alias already flipped to `blue`, verifies `name_batch._locked_write` calls `pg_advisory_unlock` BEFORE `prune_after_sync` sleeps `drain_seconds`, and verifies listing/delete failure after swap logs warning without raising `SearchIndexPending`).
4. `test_prune_sorts_by_creation_date_handles_epoch_zero_rebuild_and_drain_zero_retain` (`epoch=0` rebuild followed by blue-green `epoch=1` keeps just-retired index over ancient pre-rebuild index; `retain_previous=0` respects `drain_seconds` relative to successor `activated_at`).
5. `test_crash_recovery_covers_aborted_clone_pre_swap_ready_manual_import_multiple_unaliased_and_all_journal_kinds` (covers: (a) crashed `_clone` with `target_index == green != idx`; (b) crash right after `blue` `"ready"` before `activate`, including `manual_import` summary finalization; (c) simultaneous `[aborted_clone, retired, pending_committed]` indices with zero loop 404; (d) `blocks.write=True` left on `green`; (e) native journal outcomes for `catalog_publish`, `name_apply`, `duplicate_apply`, `event_apply`, `sync_batch`, empty `sync_ids`, and missing batch; (f) divergent `source_index`/`source_epoch` refuses silent overwrite).

- [ ] **Step 2: Run `tests/web_ui/test_kifu_search_publication.py` to confirm initial failures**
- [ ] **Step 3: Implement `search_sync.py` and `name_batch.py` (`finally` post-unlock prune)**
- [ ] **Step 4: Run `tests/web_ui/test_kifu_search_publication.py` to confirm pass and commit**

```bash
git add katrain/web/kifu/search_sync.py katrain/web/kifu/name_batch.py tests/web_ui/test_kifu_search_publication.py
git commit -m "feat(kifu-search): implement blue-green dual-index atomic switch and post-lock pruning"
```

---

### Task 3: Visibility-Safe Reader Reconciliation (`kifu.py`) & Concurrent Zero-503 Integration Tests

**Files:**
- Modify: `katrain/web/api/v1/endpoints/kifu.py:440-593`
- Create: `tests/web_ui/test_kifu_search_blue_green.py`

**Interfaces:**
- Produces in `katrain/web/api/v1/endpoints/kifu.py`:
  - `SearchStalePage(SearchUnavailable)` carrying `.stale_ids: tuple[int, ...]`, raised by `_enrich_elasticsearch_page` when `records.keys() != set(ids)` or any hit row has `duplicate_of_id is not None` or `list_hidden_reason is not None`. (External/direct callers still catch `SearchUnavailable`!)
  - Bounded visibility reconciliation loop inside `read_album_page_elasticsearch` (0 extra ES calls on clean pages; collects missing and hidden IDs into a single `stale_ids` tuple; on `SearchStalePage` up to `2` retries: runs `mget(ids)` to check alias switch AND fetch classification docs — if alias already swapped to `blue`, clears `excluded_ids`, recompiles query for `blue`, and retries; if alias still on `green`, verifies `stale.stale_ids` grew `excluded_ids`, deep-copies `compiled["query"]`, injects `{"terms": {"album_id": sorted(excluded_ids)}}` into `query["bool"].setdefault("must_not", [])`, and retries on `green`, returning HTTP 200 without hidden/deleted items, with exact Page 1 pagination/totals/preview; fails closed with `503` if `not stale.stale_ids`, no progress, or >2 retries still hit stale rows).

- [ ] **Step 1: Write failing integration tests in `tests/web_ui/test_kifu_search_blue_green.py`**

Build a thread-safe in-memory stateful HTTP ES transport (`StatefulBlueGreenESBackend`) wired to BOTH real `ElasticsearchClient(role="writer")` AND real `AsyncElasticsearchClient(role="read")` (ensuring real term/album filtering, `_index` on missing `mget` docs, `_count`, `_clone`, `_aliases`, `_recovery`, `_settings`), plus SQLite `sessionmaker` + FastAPI endpoints (`read_album_page_elasticsearch`, `kifu_search_ready`):
1. `test_concurrent_readers_zero_503_during_slow_projection_and_swap`: background writer updates player name while asyncio loop blasts continuous `q=""`, `q="王星昊"`, `player_id=...`, and `kifu_search_ready` probes across PG commit, slow `_project_actions`, slow `_bulk`, `POST /_aliases`, and post-swap; asserts 0 HTTP 503s, `epoch=1` pre-swap consistency, `epoch=2` post-swap updated names!
2. `test_visibility_hiding_dedup_before_swap_and_on_bulk_failure_still_returns_200`: hides/deduplicates (`duplicate_of_id` and `list_hidden_reason`) an album appearing on Page 1 while `blue` projection pauses (and again when `fail_bulk=True`), asserts `read_album_page_elasticsearch` reconciles visibility without 503, preserves exact `page_size`/adjusted `total`/valid `preview` without returning hidden album, then activates `blue` cleanly and serves `200`.
3. `test_inflight_reader_spanning_multiple_swaps_completes_200_via_drain_guard`: pauses reader after `mget` on `g1` AND again before final `get_document`, executes swaps `g1 -> g2 -> g3` with `drain_seconds` / `retain_previous`, asserts in-flight reader finishes HTTP 200 without 404/503!
4. `test_repeated_swaps_prune_obsolete_indices_and_never_touch_foreign_indices`: seeds `smartbox-chess-kifu-search-g9`, runs 3 swaps `g1 -> g2 -> g3 -> g4`, checks atomic single `POST /_aliases`, retained `g3`, deleted `g1`/`g2`, and untouched chess index.

- [ ] **Step 2: Run `tests/web_ui/test_kifu_search_blue_green.py` to verify failure on visibility reconciliation**
- [ ] **Step 3: Implement `SearchStalePage` & bounded visibility reconciliation in `katrain/web/api/v1/endpoints/kifu.py`**
- [ ] **Step 4: Run `tests/web_ui/test_kifu_search_blue_green.py` and `tests/web_ui/test_kifu_es_contract.py` to verify pass and commit**

```bash
git add katrain/web/api/v1/endpoints/kifu.py tests/web_ui/test_kifu_search_blue_green.py
git commit -m "feat(kifu-search): reconcile pre-swap stale PG visibility without reader 503s"
```

---

### Task 4: CLI Lock/Epoch Hygiene (`kifu_search_index.py`) & Cross-Suite Test Alignment

**Files:**
- Modify: `scripts/kifu_search_index.py:241-398,510-545`
- Modify: `tests/web_ui/test_kifu_search_es.py`
- Modify: `tests/web_ui/test_kifu_catalog_standardization.py:708-831`
- Modify: `tests/web_ui/test_kifu_hourly_catalog_consistency.py:209-242`
- Modify: `tests/web_ui/test_kifu_numadate_canonical_correction.py:699-759`

**Changes:**
- `scripts/kifu_search_index.py`:
  - Add `_cleanup_aborted_candidates(client)`: runs under `_locked_write(engine, lock_timeout_ms=10000, _search_maintenance=True)` **before** `disk_free < 25 * GIB` in `do_build`; lists `kifu-search-*` unaliased indices and deletes ONLY indices missing `sync-state` (or 503 unassigned clones with non-active `_recovery`), with `doc_kind != "sync_state"`, `target_index != idx`, or `status == "building"` — NEVER deleting `search_sync` `"pending"` or `"ready"` candidates!
  - In `do_build(..., replace=True)`: set initial `epoch` on new index to `(max existing ready epoch + 1)` when `replace=True` and existing alias/indices exist (keeping `epoch=0` for clean initial builds with no prior alias/indices). Record `diagnostics["build_kind"] = "cli_build"` and `diagnostics["build_catalog_watermark"]` (`[max_album_id, total_albums, visible_albums, max_name_batch_id, max_event_batch_id]`) alongside `diagnostics.verification`.
  - In `do_activate(client, args, *, engine=None)`: accept optional `engine` (passed by `main()`), hold `_locked_write(engine, lock_timeout_ms=10000, _search_maintenance=True)` around readiness/PG freshness watermark check + swap when `engine is not None`; verify current PG `build_catalog_watermark` still matches candidate verification when `replace` is True (refusing stale activation even after count-neutral renames/visibility flips); if replacing an existing active `old_index`, bump `args.index` `epoch = max(state["epoch"], old_epoch + 1)` and `diagnostics["retired_from"] = old_index` BEFORE swap, swap via `_activate_and_confirm(client, args.index, previous=old_index)`, update `activated_at = time.time()` best-effort post-swap, and THEN run `prune_after_sync(prune_context, client=client, engine=engine)` AFTER `_locked_write` exits (passing `client=client` so admin CLI works without `KIFU_ES_WRITER_API_KEY`) when `replace` is True!
  - Add `"recover-pending"` CLI subcommand dispatched in the writer branch (`elif args.command in {"sync-ids", "sync-batch", "recover-pending"}:`) using `recover_pending(engine)` (no `admin` ES key needed).
- Align test assertions across:
  - `tests/web_ui/test_kifu_catalog_standardization.py` (all 4 tests lines 708–831 including `test_production_cli_uses_es_coordinator_for_apply_and_undo`)
  - `tests/web_ui/test_kifu_hourly_catalog_consistency.py:209-242` (`es.state["status"] == "ready"` while `es.blue_state["status"] == "pending"`)
  - `tests/web_ui/test_kifu_numadate_canonical_correction.py:699-759` (`es.state["status"] == "ready"` while `es.blue_state` holds pending `"name_apply"` ref before `recover_pending` swaps alias!)

- [ ] **Step 1: Add CLI tests in `tests/web_ui/test_kifu_search_es.py` & update cross-suite test assertions**
- [ ] **Step 2: Run targeted tests to confirm failures before `scripts/kifu_search_index.py` edit**
- [ ] **Step 3: Implement `scripts/kifu_search_index.py` updates**
- [ ] **Step 4: Run full kifu + cron suite & `black --check -l 120`**

```bash
.venv/bin/pytest tests/web_ui/test_kifu_search_es.py tests/web_ui/test_kifu_search_publication.py tests/web_ui/test_kifu_search_blue_green.py tests/web_ui/test_kifu_es_contract.py tests/web_ui/test_kifu_search_documents.py tests/web_ui/test_kifu_catalog_standardization.py tests/web_ui/test_kifu_hourly_catalog_consistency.py tests/web_ui/test_kifu_numadate_canonical_correction.py tests/cron/test_kifu_ingest_preflight.py tests/cron/test_kifu_hourly_orchestration.py tests/cron/test_kifu_ingest.py tests/test_kifu_incremental_cli.py -q
.venv/bin/black --check -l 120 katrain/web/kifu/search_es.py katrain/web/kifu/search_sync.py katrain/web/kifu/name_batch.py katrain/web/api/v1/endpoints/kifu.py scripts/kifu_search_index.py tests/web_ui/test_kifu_search_es.py tests/web_ui/test_kifu_search_publication.py tests/web_ui/test_kifu_search_blue_green.py tests/web_ui/test_kifu_catalog_standardization.py tests/web_ui/test_kifu_hourly_catalog_consistency.py tests/web_ui/test_kifu_numadate_canonical_correction.py
```

- [ ] **Step 5: Commit Task 4**

```bash
git add scripts/kifu_search_index.py tests/web_ui/test_kifu_search_es.py tests/web_ui/test_kifu_catalog_standardization.py tests/web_ui/test_kifu_hourly_catalog_consistency.py tests/web_ui/test_kifu_numadate_canonical_correction.py
git commit -m "feat(kifu-search): add serialized replace activation, orphan cleanup, recover-pending CLI, and align tests"
```

---

### Post-Implementation Rollout Notes (Phase 5 Reference)

1. **ES Writer Key Privilege Update on Both Servers:** Existing `KIFU_ES_WRITER_API_KEY` tokens on `home-ubuntu` and `ucloud-v100` were issued with inline `role_descriptors` lacking `create_index`, `delete_index`, `manage`. During Stage 5 deployment on each server, update role `kifu_search_writer` and mint/install updated `KIFU_ES_WRITER_API_KEY` (verified with `_has_privileges` strictly for `kifu-search` & `kifu-search-*` only, `cluster: []`, zero access to `smartbox-chess-*`/`smartbox-xiangqi-*`), updating `katrain-cron` (`es_api_keys.env`) on `home-ubuntu` and `katrain-ucloud-katrain-web-1` (`es_api_keys.env`) on `ucloud-v100` while preserving all unrelated env vars/mounts/networks and keeping `KIFU_ES_READ_API_KEY` read-only on `katrain-web`. Invalidate old writer API keys only after confirming new key health.
2. **Pre-test Disk Cleanup on `home-ubuntu`:** `home-ubuntu` root disk is currently at 86% (exceeding ES's 85% low watermark). Run Step 9 stale backup container & unused image cleanup on `home-ubuntu` so disk drops safely below 75% before verifying live blue-green swaps.
3. **4-Step Integration & Release:** Merge `origin/develop` -> feature branch, run tests, commit & push feature -> merge to `develop` via clean worktree & push -> advance `smartbox-software/vendor/katrain` & push -> deploy to BOTH `home-ubuntu` and `ucloud-v100` preserving role configs, verify live searches + bounded write zero-503 + `/_cat/indices` + `/_cat/aliases`, and complete Step 9 cleanup on both servers.
