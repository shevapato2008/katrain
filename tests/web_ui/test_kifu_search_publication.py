"""Search writes follow real catalog commits, including replay and recovery."""

from copy import deepcopy
from datetime import datetime, timezone
import importlib.util
import json
import time

import pytest
from sqlalchemy import create_engine, select

from katrain.web.core.models_db import Base, KifuAlbum, KifuNameBatch, KifuNameSourceRegistry
from katrain.web.kifu import name_batch
from katrain.web.kifu.name_candidates import canonical_sha256
from katrain.web.kifu.search_es import SearchUnavailable


def module():
    assert importlib.util.find_spec("katrain.web.kifu.search_sync") is not None, "post-commit search sync is missing"
    from katrain.web.kifu import search_sync

    return search_sync


def _matches_query(doc, query):
    if not isinstance(doc, dict):
        return False
    if not query or "match_all" in query:
        return True
    if "term" in query:
        for field, want in query["term"].items():
            return doc.get(field) == want
    if "terms" in query:
        for field, wants in query["terms"].items():
            return doc.get(field) in wants
    if "bool" in query:
        clauses = query["bool"].get("filter", []) + query["bool"].get("must", [])
        return all(_matches_query(doc, clause) for clause in clauses)
    return False


class ES:
    def __init__(self):
        from types import SimpleNamespace

        self.alias = "kifu-search"
        self.settings = SimpleNamespace(index_alias=self.alias, role="writer")
        self._clock_ms = max(1_700_000_000_000, int(time.time() * 1000))
        initial_index = "kifu-search-test-1"
        self.indices = {
            initial_index: {
                "aliases": {self.alias: {}},
                "settings": {
                    "index": {
                        "creation_date": str(self._next_creation_date_ms()),
                        "number_of_shards": 1,
                        "number_of_replicas": 0,
                        "refresh_interval": "1s",
                    }
                },
                "docs": {
                    "sync-state": {
                        "doc_kind": "sync_state",
                        "status": "ready",
                        "schema_version": "kifu-search-v1",
                        "strict_mode": False,
                        "epoch": 4,
                        "target_index": initial_index,
                        "operation_type": None,
                        "operation_ref": None,
                    }
                },
                "recovery": {initial_index: {"shards": [{"stage": "DONE"}]}},
            }
        }
        self.actions, self.events, self.lifecycle_events = [], [], []
        self.mget_batches = []
        self.fail_bulk = False
        self.fail_clone = False
        self.fail_activate = False
        self.fail_list_indices = False
        self.fail_verify_delete = False
        self.count_override = None

    def _next_creation_date_ms(self):
        self._clock_ms = max(self._clock_ms + 1, int(time.time() * 1000))
        return self._clock_ms

    @property
    def active_index(self):
        return self.resolve_index()

    @property
    def state(self):
        return self.indices[self.active_index]["docs"]["sync-state"]

    @state.setter
    def state(self, value):
        self.indices[self.active_index]["docs"]["sync-state"] = value

    def creation_date(self, index):
        return int(self.indices[index]["settings"]["index"]["creation_date"])

    def diagnostics(self, index=None):
        target = self.active_index if index is None else index
        return self.indices[target]["docs"]["sync-state"].get("diagnostics", {})

    def blue_state(self, index=None):
        if index is not None:
            entry = self.indices.get(index)
            return entry["docs"].get("sync-state") if entry else None
        active = set(self.resolve_aliases())
        candidates = [
            (self.creation_date(name), name, meta["docs"].get("sync-state"))
            for name, meta in self.indices.items()
            if name not in active
        ]
        if not candidates:
            return None
        candidates.sort()
        return candidates[-1][2]

    def _is_write_blocked(self, index):
        cfg = self.indices[index]["settings"]["index"]
        blocks = cfg.get("blocks", {})
        for name in ("write", "read_only", "read_only_allow_delete"):
            if blocks.get(name) in (True, "true") or cfg.get(f"blocks.{name}") in (True, "true"):
                return True
        return False

    def create_index(self, index, *, creation_date_ms=None, docs=None, recovery=None):
        self.indices[index] = {
            "aliases": {},
            "settings": {
                "index": {
                    "creation_date": str(
                        self._next_creation_date_ms() if creation_date_ms is None else creation_date_ms
                    ),
                    "number_of_shards": 1,
                    "number_of_replicas": 0,
                    "refresh_interval": "1s",
                }
            },
            "docs": deepcopy(docs) if docs is not None else {},
            "recovery": deepcopy(recovery) if recovery is not None else {index: {"shards": [{"stage": "DONE"}]}},
        }
        return {"acknowledged": True, "shards_acknowledged": True}

    def resolve_aliases(self, alias=None):
        target = self.alias if alias is None else alias
        return sorted(name for name, meta in self.indices.items() if target in meta["aliases"])

    def alias_exists(self, alias=None):
        return bool(self.resolve_aliases(alias))

    def resolve_index(self, alias=None):
        targets = self.resolve_aliases(alias)
        if len(targets) != 1:
            raise SearchUnavailable("Elasticsearch alias must name exactly one concrete index")
        return targets[0]

    def list_indices(self, *, prefix=None):
        if self.fail_list_indices:
            raise SearchUnavailable("list_indices failed", status_code=503, transient=True)
        want = f"{self.alias}-" if prefix is None else prefix.rstrip("*")
        return {
            name: {"aliases": deepcopy(meta["aliases"]), "settings": deepcopy(meta["settings"])}
            for name, meta in self.indices.items()
            if name.startswith(want)
        }

    def index_settings(self, index):
        if index not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        return deepcopy(self.indices[index]["settings"]["index"])

    def update_settings(self, settings, *, index=None):
        if index not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        cfg = self.indices[index]["settings"]["index"]
        blocks = cfg.setdefault("blocks", {})
        for key, value in settings.items():
            clean = key.removeprefix("index.")
            if clean.startswith("blocks."):
                block_key = clean.removeprefix("blocks.")
                if value is None:
                    blocks.pop(block_key, None)
                    cfg.pop(clean, None)
                else:
                    blocks[block_key] = value
            elif value is None:
                cfg.pop(clean, None)
            else:
                cfg[clean] = value
        self.lifecycle_events.append(("update_settings", index, deepcopy(settings)))
        return {"acknowledged": True}

    def ensure_writable(self, index):
        cfg = self.index_settings(index)
        blocks = cfg.get("blocks", {})
        if blocks.get("read_only") in (True, "true") or blocks.get("read_only_allow_delete") in (True, "true"):
            raise SearchUnavailable(f"Elasticsearch index {index} has a read-only block")
        if blocks.get("write") not in (True, "true") and cfg.get("blocks.write") not in (True, "true"):
            return False
        self.update_settings({"blocks.write": None}, index=index)
        self.lifecycle_events.append(("ensure_writable", index))
        return True

    def clone_index(self, source, target, *, settings=None):
        if source not in self.indices:
            raise SearchUnavailable("clone source missing", status_code=404)
        if target in self.indices:
            raise SearchUnavailable(f"clone target {target} already exists")
        if source == target:
            raise ValueError("clone source and target must be distinct")
        self.update_settings({"blocks.write": True}, index=source)
        try:
            if self.fail_clone == "partial":
                self.create_index(target, docs={}, recovery={target: {"shards": []}})
                err = SearchUnavailable("Elasticsearch index clone was not fully acknowledged")
                err.created_index = target
                raise err
            if self.fail_clone:
                raise SearchUnavailable("clone failed", status_code=503, transient=True)
            src_meta = self.indices[source]
            dst_cfg = deepcopy(src_meta["settings"]["index"])
            dst_cfg["creation_date"] = str(self._next_creation_date_ms())
            dst_cfg["number_of_replicas"] = 0
            dst_cfg["refresh_interval"] = "-1"
            dst_cfg.pop("blocks", None)
            dst_cfg.pop("blocks.write", None)
            for k, v in (settings or {}).items():
                dst_cfg[k.removeprefix("index.")] = v
            self.indices[target] = {
                "aliases": {},
                "settings": {"index": dst_cfg},
                "docs": deepcopy(src_meta["docs"]),
                "recovery": {target: {"shards": [{"stage": "DONE"}]}},
            }
            self.lifecycle_events.append(("clone", source, target))
            return {"acknowledged": True, "shards_acknowledged": True}
        finally:
            if self.fail_clone != "keep_write_block":
                self.update_settings({"blocks.write": None}, index=source)

    def get_document(self, document_id, *, index=None):
        target = self.active_index if index is None else index
        if target not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        entry = self.indices[target]
        if entry.get("fail_get_status") is not None:
            raise SearchUnavailable("shard not active", status_code=entry["fail_get_status"])
        docs = entry["docs"]
        if document_id not in docs:
            return {"_index": target, "_id": document_id, "found": False}
        return {"_index": target, "_id": document_id, "found": True, "_source": deepcopy(docs[document_id])}

    def put_document(self, document_id, body, *, index=None, refresh=False):
        target = self.active_index if index is None else index
        if target not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        if self._is_write_blocked(target):
            raise SearchUnavailable("index write blocked", status_code=403)
        self.indices[target]["docs"][document_id] = deepcopy(body)
        if document_id == "sync-state" and isinstance(body, dict) and "status" in body:
            self.events.append(body["status"])
        return {"_index": target, "_id": document_id, "result": "updated"}

    def mget(self, ids, *, index=None):
        target = self.active_index if index is None else index
        ids = list(ids)
        self.mget_batches.append((target, list(ids)))
        return {"docs": [self.get_document(doc_id, index=target) for doc_id in ids]}

    def bulk(self, actions, *, index=None, retry_transient=False):
        target = self.active_index if index is None else index
        if target not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        if self._is_write_blocked(target):
            raise SearchUnavailable("index write blocked", status_code=403)
        self.actions.extend(deepcopy(actions))
        if callable(self.fail_bulk):
            return self.fail_bulk(target, actions, self.indices[target]["docs"])
        if self.fail_bulk:
            raise RuntimeError("ES failed")
        docs = self.indices[target]["docs"]
        items = []
        for action in actions:
            op = action.get("_op_type", "index")
            doc_id = action["_id"]
            if op == "delete":
                existed = doc_id in docs
                docs.pop(doc_id, None)
                items.append({"delete": {"_id": doc_id, "status": 200 if existed else 404}})
            else:
                docs[doc_id] = deepcopy(action["_source"])
                items.append({"index": {"_id": doc_id, "status": 200}})
        return {"errors": False, "items": items}

    def refresh(self, *, index=None):
        target = self.active_index if index is None else index
        if target not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        self.events.append("refresh")
        return {"_shards": {"total": 1, "successful": 1, "failed": 0}}

    def count_documents(self, query, *, index=None):
        target = self.active_index if index is None else index
        if target not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        if callable(self.count_override):
            override = self.count_override(target, query)
            if override is not None:
                return override
        return sum(1 for doc in self.indices[target]["docs"].values() if _matches_query(doc, query))

    def search(self, body, *, index=None):
        target = self.active_index if index is None else index
        if target not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        query = body.get("query", {"match_all": {}})
        matched = [
            {"_id": doc_id, "_index": target, "_source": deepcopy(doc)}
            for doc_id, doc in self.indices[target]["docs"].items()
            if _matches_query(doc, query)
        ]
        size = body.get("size", 10)
        return {
            "timed_out": False,
            "_shards": {"total": 1, "successful": 1, "failed": 0},
            "hits": {"total": {"value": len(matched), "relation": "eq"}, "hits": matched[:size]},
        }

    def activate(self, index, *, previous=None):
        if index not in self.indices:
            raise SearchUnavailable("target index not found", status_code=404)
        current = self.resolve_aliases()
        if previous is not None and current != [previous]:
            raise SearchUnavailable("Elasticsearch alias changed before activation")
        if callable(self.fail_activate):
            self.fail_activate(index, previous)
        if self.fail_activate is True:
            raise SearchUnavailable("activate failed", status_code=503, transient=True)
        for name in current:
            self.indices[name]["aliases"].pop(self.alias, None)
        self.indices[index]["aliases"][self.alias] = {}
        self.lifecycle_events.append(("activate", previous, index))
        if self.fail_activate == "after_swap":
            raise SearchUnavailable("activate response lost after swap", transient=True)
        return {"acknowledged": True, "errors": False}

    def delete_index(self, index):
        if self.fail_verify_delete:
            raise SearchUnavailable("delete_index failed", status_code=503)
        if index not in self.indices:
            raise SearchUnavailable("index not found", status_code=404)
        if self.indices[index]["aliases"]:
            raise SearchUnavailable("refusing to delete an aliased/non-concrete index")
        recovery = self.indices[index].get("recovery", {})
        if recovery:
            shards = recovery.get(index, {}).get("shards", [])
            if any(shard.get("stage") != "DONE" for shard in shards):
                raise SearchUnavailable("candidate has an active recovery")
        del self.indices[index]
        self.lifecycle_events.append(("delete", index))
        return {"acknowledged": True}

    def request(self, method, path, *, json=None, content=None, params=None, missing=False, timeout=None):
        if method == "GET" and path.endswith("/_recovery"):
            idx = path.strip("/").split("/")[0]
            if idx not in self.indices:
                raise SearchUnavailable("index not found", status_code=404)
            return deepcopy(self.indices[idx].get("recovery", {}))
        raise SearchUnavailable(f"unsupported mock request: {method} {path}", status_code=404)

    def close(self):
        pass


@pytest.fixture
def setup(tmp_path, monkeypatch):
    sync = module()
    engine = create_engine(f"sqlite:///{tmp_path}/writer.db")
    Base.metadata.create_all(engine)
    es = ES()
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.delenv("KIFU_STRICT_NAMES", raising=False)
    monkeypatch.setattr(sync, "_writer_client", lambda: es)
    yield sync, engine, es
    engine.dispose()


def _album_doc(album_id, *, visible=True, player_black="B"):
    return {
        "_op_type": "index",
        "_id": f"album:{album_id}",
        "_source": {
            "doc_kind": "album",
            "id": album_id,
            "album_id": album_id,
            "list_visible": visible,
            "player_black": player_black,
        },
    }


def _seed_pending_candidate(
    es,
    candidate_name,
    *,
    epoch=5,
    operation_type="name_apply",
    operation_ref=None,
    source_index="kifu-search-test-1",
    source_epoch=4,
    status="pending",
    extra_diagnostics=None,
    clone_from=None,
):
    clone_src = source_index if clone_from is None else clone_from
    es.clone_index(clone_src, candidate_name)
    diag = {
        "source_index": source_index,
        "source_epoch": source_epoch,
        "source_album_count": es.count_documents({"term": {"doc_kind": "album"}}, index=clone_src),
        "source_visible_count": es.count_documents(
            {"bool": {"filter": [{"term": {"doc_kind": "album"}}, {"term": {"list_visible": True}}]}},
            index=clone_src,
        ),
        "pg_synced_before": True,
        **(extra_diagnostics or {}),
    }
    state = {
        "doc_kind": "sync_state",
        "status": status,
        "schema_version": "kifu-search-v1",
        "strict_mode": False,
        "epoch": epoch,
        "target_index": candidate_name,
        "operation_type": operation_type if status == "pending" else None,
        "operation_ref": operation_ref if status == "pending" else None,
        "diagnostics": diag,
    }
    es.put_document("sync-state", state, index=candidate_name, refresh=True)
    return state


def test_rollback_restores_gate_without_album_writes(setup, monkeypatch):
    sync, engine, es = setup
    monkeypatch.setattr(sync, "_operation_scope", lambda conn, kind, ref: sync.ChangeScope())
    with pytest.raises(ValueError, match="reject"):
        with name_batch._locked_write(engine, search_operation=("name_apply", {"bundle_sha256": "a" * 64})) as conn:
            assert es.state["status"] == "ready"
            assert es.state["epoch"] == 4
            blue = es.blue_state()
            assert blue is not None
            assert blue["status"] == "pending"
            assert blue["epoch"] == 5
            conn.execute(
                KifuAlbum.__table__.insert().values(
                    id=1, player_black="B", player_white="W", sgf_content="(;)", source_path="x"
                )
            )
            raise ValueError("reject")
    with engine.connect() as conn:
        assert conn.scalar(select(KifuAlbum.id)) is None
    assert es.actions == []
    assert es.blue_state() is None
    assert list(es.indices) == ["kifu-search-test-1"]
    assert es.state["status"] == "ready"
    assert es.state["epoch"] == 4


def test_sync_reads_only_after_real_commit_and_leaves_repairable_pending(setup, monkeypatch):
    sync, engine, es = setup
    monkeypatch.setattr(sync, "_operation_scope", lambda conn, kind, ref: sync.ChangeScope(album_ids={1}))

    def actions(conn, scope):
        with engine.connect() as observer:
            assert observer.scalar(select(KifuAlbum.id)) == 1
        return [_album_doc(1)]

    monkeypatch.setattr(sync, "_project_actions", actions)
    es.fail_bulk = True
    with pytest.raises(sync.SearchIndexPending) as error:
        with name_batch._locked_write(engine, search_operation=("name_apply", {"bundle_sha256": "a" * 64})) as conn:
            conn.execute(
                KifuAlbum.__table__.insert().values(
                    id=1, player_black="B", player_white="W", sgf_content="(;)", source_path="x"
                )
            )
    assert error.value.operation_ref == {"bundle_sha256": "a" * 64}
    assert es.state["status"] == "ready"
    assert es.resolve_index() == "kifu-search-test-1"
    blue = es.blue_state()
    assert blue["status"] == "pending"
    assert blue["operation_ref"] == {"bundle_sha256": "a" * 64}
    with engine.connect() as conn:
        assert conn.scalar(select(KifuAlbum.id)) == 1


def test_old_unknown_pending_blocks_new_pg_business(setup):
    sync, engine, es = setup
    _seed_pending_candidate(
        es,
        "kifu-search-test-2",
        epoch=5,
        operation_type="unrecognized",
        operation_ref={"opaque": "x"},
    )
    entered = False
    with pytest.raises(sync.SearchIndexPending):
        with name_batch._locked_write(engine, search_operation=("name_apply", {"bundle_sha256": "a" * 64})):
            entered = True
    assert not entered
    assert es.state["status"] == "ready"
    assert es.state["epoch"] == 4
    assert es.blue_state("kifu-search-test-2")["operation_ref"] == {"opaque": "x"}
    assert es.blue_state("kifu-search-test-2")["epoch"] == 5


def test_pending_before_native_journal_crash_restores_ready_same_epoch(setup):
    sync, engine, es = setup
    _seed_pending_candidate(
        es,
        "kifu-search-test-2",
        epoch=5,
        operation_type="name_apply",
        operation_ref={"bundle_sha256": "b" * 64},
    )
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 4}
    assert es.resolve_index() == "kifu-search-test-1"
    assert es.state["epoch"] == 4
    assert es.state["status"] == "ready"
    assert es.blue_state() is None
    assert es.actions == []


def test_manual_prefile_is_private_bounded_and_recovers_actual_keys(setup, tmp_path):
    sync, engine, es = setup
    path = tmp_path / "manual-import.json"
    with engine.begin() as conn:
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=7, player_black="B", player_white="W", sgf_content="(;)", source_path="old.sgf"
            )
        )
    ref = sync.prepare_manual_import(
        path,
        "d" * 64,
        [{"source_path": "missing.sgf", "old_album_id": 7}, {"source_path": "new.sgf", "old_album_id": None}],
    )
    assert path.stat().st_mode & 0o777 == 0o600
    assert "(;)" not in path.read_text()
    with engine.connect() as conn:
        scope = sync._operation_scope(conn, "manual_import", ref)
    assert scope.album_ids == {7}
    with pytest.raises(ValueError, match="unresolved"):
        sync.prepare_manual_import(path, "e" * 64, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["test_published", "test_verified", "prod_published"])
async def test_durable_reentry_repairs_original_manifest_before_verification(monkeypatch, phase):
    from katrain.cron.jobs.kifu_ingest import resume_batch
    from katrain.kifu_ingest.sync import LANGUAGES

    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    manifest = {"publication_key": "same-manifest", "games": []}
    receipt = {"batch_id": 9, "games": []}
    verification = {
        "status": "verified",
        "manifest_sha256": "d" * 64,
        "games": len(manifest["games"]),
        "checks": [{"album_id": game["album_id"], "lang": lang} for game in receipt["games"] for lang in LANGUAGES],
    }

    class Store:
        row = {"status": phase, "test_receipt": receipt, "test_verification": verification, "prod_receipt": receipt}

        def get_batch(self, key):
            return self.row

        def advance_batch(self, key, status, *, expected_status, receipt):
            assert self.row["status"] == expected_status
            self.row = {
                **self.row,
                "status": status,
                {
                    "test_verified": "test_verification",
                    "prod_published": "prod_receipt",
                    "prod_synced": "prod_verification",
                }[status]: receipt,
            }
            return self.row

    events = []

    def local(package, digest):
        assert package is manifest and digest == "d" * 64
        events.append("local repair")
        return receipt

    def restricted(package, digest, original_verification):
        assert package is manifest and digest == "d" * 64
        if phase == "prod_published":
            assert original_verification is verification
        events.append("restricted same-manifest replay")
        return {"receipt": receipt}

    def test_verify(package, original_receipt):
        assert original_receipt is receipt
        events.append("test verify")
        return verification

    def prod_verify(package, original_receipt):
        assert original_receipt is receipt
        events.append("prod verify")
        return verification

    result = await resume_batch(
        Store(),
        manifest,
        "d" * 64,
        test_publish=local,
        test_verify=test_verify,
        sync=restricted,
        prod_verify=prod_verify,
    )
    assert result["status"] == "prod_synced"
    if phase == "prod_published":
        assert events == ["restricted same-manifest replay", "prod verify"]
    elif phase == "test_published":
        assert events == ["local repair", "test verify", "restricted same-manifest replay", "prod verify"]
    else:
        assert events == ["local repair", "restricted same-manifest replay", "prod verify"]


def test_catalog_commit_failure_retry_reuses_native_receipt_and_old_raw_scope(tmp_path, monkeypatch):
    from tests.web_ui.test_kifu_incremental_catalog import make_engine, manifest, publish

    sync = module()
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "disabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    engine = make_engine(tmp_path / "catalog.db")
    es = ES()
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    monkeypatch.setattr(sync, "_writer_client", lambda: es)
    seen = []

    def actions(conn, scope):
        seen.append(set(scope.album_ids))
        return [_album_doc(value) for value in sorted(scope.album_ids)]

    monkeypatch.setattr(sync, "_project_actions", actions)
    es.fail_bulk = True
    value = manifest()
    with pytest.raises(sync.SearchIndexPending):
        publish(engine, value)
    with engine.connect() as conn:
        committed_batches = list(conn.scalars(select(KifuNameBatch.id)))
        committed_albums = list(conn.scalars(select(KifuAlbum.id)))
    assert len(committed_albums) == 2
    assert 11 in seen[0]  # Existing raw-title scope, beyond the new game's ID.
    assert es.state["status"] == "ready"
    assert es.blue_state()["status"] == "pending"
    es.fail_bulk = False
    receipt = publish(engine, value)
    assert receipt["games"][0]["album_id"] != 11
    assert es.state["status"] == "ready"
    assert es.resolve_index() != "kifu-search-test-1"
    with engine.connect() as conn:
        assert list(conn.scalars(select(KifuNameBatch.id))) == committed_batches
        assert list(conn.scalars(select(KifuAlbum.id))) == committed_albums
    engine.dispose()


def test_real_publication_undo_projects_physically_deleted_id(tmp_path, monkeypatch):
    from tests.web_ui.test_kifu_incremental_catalog import make_engine, manifest, publish
    from katrain.kifu_ingest.catalog import undo_publication

    sync = module()
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "disabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    engine = make_engine(tmp_path / "undo.db")
    receipt = publish(engine, manifest())
    new_id = receipt["games"][0]["album_id"]
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    es = ES()
    monkeypatch.setattr(sync, "_writer_client", lambda: es)

    def actions(conn, scope):
        existing = set(conn.scalars(select(KifuAlbum.id).where(KifuAlbum.id.in_(scope.album_ids))))
        return [{"_op_type": "delete", "_id": f"album:{value}"} for value in scope.album_ids - existing]

    monkeypatch.setattr(sync, "_project_actions", actions)
    undo_publication(engine, receipt["batch_id"])
    assert {"_op_type": "delete", "_id": f"album:{new_id}"} in es.actions
    with engine.connect() as conn:
        assert conn.scalar(select(KifuAlbum.id).where(KifuAlbum.id == new_id)) is None
    engine.dispose()


def test_pg_original_session_keys_survive_commit_through_sync(monkeypatch):
    from types import SimpleNamespace

    sync = module()
    events = []

    class Result:
        def scalar_one(self):
            return True

    class Connection:
        invalidated = False

        def execution_options(self, **kwargs):
            return self

        def begin(self):
            events.append("begin")

        def execute(self, statement, parameters=None):
            events.append(str(statement))
            return Result()

        def exec_driver_sql(self, statement, parameters=None):
            events.append((statement, parameters))
            return Result()

        def commit(self):
            events.append("commit")

        def rollback(self):
            events.append("rollback")

        def invalidate(self):
            self.invalidated = True

        def close(self):
            events.append("close")

    connection = Connection()
    engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=lambda: connection)
    monkeypatch.setattr(sync, "begin_sync", lambda conn, *args: events.append("pending") or object())
    monkeypatch.setattr(sync, "finish_sync", lambda conn, token: events.append("sync"))
    monkeypatch.setattr(sync, "cancel_sync", lambda token: events.append("cancel"))
    with name_batch._locked_write(engine, search_operation=("name_apply", {"bundle_sha256": "a" * 64})):
        events.append("business")
    acquisitions = [
        (statement, params)
        for statement, params in (item for item in events if isinstance(item, tuple))
        if statement == "SELECT pg_advisory_lock(%s)"
    ]
    assert acquisitions == [
        ("SELECT pg_advisory_lock(%s)", (720220261002,)),
        ("SELECT pg_advisory_lock(%s)", (720220261003,)),
    ]
    assert events.index("pending") < events.index("business")
    assert events[events.index("business") + 1 : events.index("sync")] == ["commit"]
    unlock = next(
        index
        for index, item in enumerate(events)
        if isinstance(item, tuple) and item[0] == "SELECT pg_advisory_unlock(%s)"
    )
    assert events.index("sync") < unlock
    assert "cancel" not in events


def test_partial_bulk_failure_never_marks_ready(setup, monkeypatch):
    sync, engine, es = setup
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [{"_op_type": "delete", "_id": "album:7"}])
    es.bulk = lambda *args, **kwargs: {"errors": True, "items": [{"delete": {"status": 429, "error": "busy"}}]}
    with pytest.raises(sync.SearchIndexPending):
        with name_batch._locked_write(engine, search_operation=("sync_ids", {"album_ids": [7]})):
            pass
    assert es.state["status"] == "ready"
    assert es.blue_state()["status"] == "pending"
    assert "refresh" not in es.events


def test_target_mismatch_blocks_pg_before_pending(setup):
    sync, engine, es = setup
    es.state["target_index"] = "other-environment"
    with pytest.raises(sync.SearchIndexPending):
        with name_batch._locked_write(engine, search_operation=("sync_ids", {"album_ids": [7]})):
            pytest.fail("business transaction must not start")
    assert es.events == []


def test_native_name_undo_reentry_after_es_failure_reports_recovered_success(tmp_path, monkeypatch):
    from tests.web_ui.test_kifu_name_batch import player_bundle, registry
    from katrain.web.kifu.name_inventory import build_inventory
    from katrain.web.core.models_db import KifuRawEventValue, KifuPlayer

    sync = module()
    engine = create_engine(f"sqlite:///{tmp_path}/name-undo.db")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(KifuPlayer.__table__.insert().values(id=17, canonical_name="吴清源"))
        conn.execute(
            KifuRawEventValue.__table__.insert().values(
                id=7, raw_value="GNUGo3.8", category="program_source_label", review_status="approved"
            )
        )
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=11,
                black_player_id=17,
                player_black="吴清源九段",
                player_white="Unknown",
                event="GNUGo3.8",
                sgf_content="(;)",
                source_path="one.sgf",
            )
        )
    inv = build_inventory(engine)
    bundle, evidence = player_bundle(inv)
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "disabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    result = name_batch.apply_bundle(engine, bundle, registry(), inv, evidence)
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    es = ES()
    monkeypatch.setattr(sync, "_writer_client", lambda: es)
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [{"_op_type": "delete", "_id": "term:gone"}])
    es.fail_bulk = True
    with pytest.raises(sync.SearchIndexPending):
        name_batch.undo_batch(engine, result["batch_id"])
    assert es.state["status"] == "ready"
    assert es.blue_state()["status"] == "pending"
    es.fail_bulk = False
    replay = name_batch.undo_batch(engine, result["batch_id"])
    assert replay["status"] == "already_undone"
    assert es.state["status"] == "ready"
    assert es.resolve_index() != "kifu-search-test-1"
    engine.dispose()


def test_real_projection_after_publish_includes_five_displays_and_deletes_on_undo(tmp_path, monkeypatch):
    from tests.web_ui.test_kifu_incremental_catalog import make_engine, manifest, publish
    from katrain.kifu_ingest.catalog import undo_publication

    sync = module()
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "disabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "legacy")
    monkeypatch.setenv("KIFU_STRICT_NAMES", "1")
    engine = make_engine(tmp_path / "projected.db")
    monkeypatch.setenv("KIFU_SEARCH_SYNC_MODE", "enabled")
    monkeypatch.setenv("KIFU_SEARCH_BACKEND", "elasticsearch")
    es = ES()
    es.state["strict_mode"] = True
    monkeypatch.setattr(sync, "_writer_client", lambda: es)
    receipt = publish(engine, manifest())
    album_id = receipt["games"][0]["album_id"]
    doc = next(action["_source"] for action in es.actions if action["_id"] == f"album:{album_id}")
    assert set(doc["display"]) == {"cn", "tw", "en", "jp", "ko"}
    assert doc["display"]["en"]["event"] == "Summer Cup"
    assert doc["metadata"]["sources"] == ["19x19"]
    assert doc["list_visible"] is True
    assert any(action["_id"] == "album:11" for action in es.actions)
    es.actions.clear()
    undo_publication(engine, receipt["batch_id"])
    assert {"_op_type": "delete", "_id": f"album:{album_id}"} in es.actions
    assert es.state["status"] == "ready"
    assert es.get_document(f"album:{album_id}")["found"] is False
    engine.dispose()


def test_lost_commit_acknowledgement_stays_pending_and_original_journal_repairs(setup, monkeypatch):
    from sqlalchemy.engine import Connection

    sync, engine, es = setup
    bundle = {"fixture": "original atomic operation"}
    digest = canonical_sha256(bundle)
    real_commit = Connection.commit

    def lose_acknowledgement(conn):
        real_commit(conn)
        if conn.info.pop("lose_commit_ack", False):
            raise RuntimeError("commit acknowledgement lost")

    monkeypatch.setattr(Connection, "commit", lose_acknowledgement)
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [])
    with pytest.raises(sync.SearchIndexPending, match="outcome is unknown"):
        with name_batch._locked_write(engine, search_operation=("name_apply", {"bundle_sha256": digest})) as conn:
            registry_id = conn.execute(
                KifuNameSourceRegistry.__table__.insert().values(version="test", sha256="1" * 64, registry={})
            ).inserted_primary_key[0]
            conn.execute(
                KifuNameBatch.__table__.insert().values(
                    bundle_sha256=digest,
                    inventory_sha256="2" * 64,
                    source_registry_id=registry_id,
                    reviewed_artifact={"bundle": bundle},
                    status="applied",
                )
            )
            conn.info["lose_commit_ack"] = True
    assert es.state["status"] == "ready"
    assert es.state["epoch"] == 4
    blue = es.blue_state()
    assert blue["status"] == "pending"
    epoch = blue["epoch"]
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": epoch}
    assert es.state["epoch"] == epoch
    assert es.state["status"] == "ready"
    assert es.resolve_index() != "kifu-search-test-1"


def test_existing_hidden_album_is_reprojected_with_visible_false(setup):
    sync, engine, es = setup
    with engine.begin() as conn:
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=8,
                player_black="B",
                player_white="W",
                sgf_content="(;)",
                source_path="hidden.sgf",
                list_hidden_reason="reviewed duplicate",
            )
        )
    sync.sync_ids(engine, [8])
    doc = next(action["_source"] for action in es.actions if action["_id"] == "album:8")
    assert doc["list_visible"] is False
    assert es.get_document("album:8")["_source"]["list_visible"] is False


def test_manual_real_commit_es_failure_repairs_without_reimport(setup, tmp_path, monkeypatch):
    from scripts import import_kifu
    from sqlalchemy import func

    sync, engine, es = setup
    folder = tmp_path / "data/kifu-album/19x19"
    folder.mkdir(parents=True)
    (folder / "9.sgf").write_text("(;FF[4]GM[1]PB[Black]PW[White]EV[Test];B[aa])")
    record = tmp_path / "manual-import.json"
    monkeypatch.setattr(import_kifu, "DATA_DIR", folder.parent)
    monkeypatch.setattr(import_kifu, "engine", engine)
    monkeypatch.setenv("KIFU_SEARCH_IMPORT_RECORD", str(record))
    es.fail_bulk = True
    with pytest.raises(sync.SearchIndexPending):
        import_kifu.import_kifu()
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(KifuAlbum)) == 1
    assert es.state["status"] == "ready"
    assert es.blue_state()["status"] == "pending"
    es.fail_bulk = False
    assert sync.repair_manual_import(engine, record)["original_import_status"] == "unknown"
    assert es.state["status"] == "ready"
    assert es.resolve_index() != "kifu-search-test-1"

    summary = json.loads(record.read_text())
    assert summary["status"] == "repaired"
    assert "source_paths" not in summary
    with engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(KifuAlbum)) == 1


# ---------------------------------------------------------------------------
# New Blue-Green Protocol, Verification, Lineage, & Pruning Tests
# ---------------------------------------------------------------------------


def test_blue_green_keeps_green_ready_throughout_pg_and_projection_then_swaps_atomically(setup, monkeypatch):
    sync, engine, es = setup
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    # Pre-seed green in sync with PG (1 visible album) plus preserved non-BG diagnostic and stale BG keys
    with engine.begin() as conn:
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=1, player_black="B", player_white="W", sgf_content="(;)", source_path="1.sgf"
            )
        )
    es.put_document("album:1", _album_doc(1)["_source"], index="kifu-search-test-1")
    es.state["diagnostics"] = {
        "language_probe": {"cn": {"must_hit": True}},
        "retired_from": "kifu-search-ancient",
        "verification": {"album_count": 999},
        "build_kind": "cli_build",
        "activated_at": 1.0,
        "completed_operation_type": "old_op",
        "completed_operation_ref": {"old": 1},
    }

    # Build > 500 actions (1 updated album + 505 term docs) to exercise mget chunking at 500
    many_actions = [_album_doc(1, player_black="Updated")] + [
        {"_op_type": "index", "_id": f"term:e:t{i}", "_source": {"doc_kind": "term", "term": f"t{i}"}}
        for i in range(505)
    ]

    def project(conn, scope):
        # Throughout PG & projection, live green remains untouched and ready!
        assert es.resolve_index() == "kifu-search-test-1"
        assert es.state["status"] == "ready"
        assert es.state["epoch"] == 4
        blue = es.blue_state()
        assert blue["status"] == "pending"
        assert blue["epoch"] == 5
        diag = blue["diagnostics"]
        assert diag["language_probe"] == {"cn": {"must_hit": True}}
        assert diag["source_index"] == "kifu-search-test-1"
        assert diag["source_epoch"] == 4
        assert diag["source_album_count"] == 1
        assert diag["source_visible_count"] == 1
        assert diag["pg_synced_before"] is True
        for stale in (
            "retired_from",
            "verification",
            "build_kind",
            "activated_at",
            "completed_operation_type",
            "completed_operation_ref",
        ):
            assert stale not in diag
        return many_actions

    monkeypatch.setattr(sync, "_project_actions", project)
    es.mget_batches.clear()
    sync.sync_ids(engine, [1])

    blue1 = es.resolve_index()
    assert blue1 != "kifu-search-test-1"
    assert es.state["status"] == "ready"
    assert es.state["epoch"] == 5
    # Verify refresh_interval restored to 1s on blue
    assert es.index_settings(blue1)["refresh_interval"] == "1s"
    # Verify mget batched <= 500 per call across 506 unique action IDs
    blue_mgets = [ids for target, ids in es.mget_batches if target == blue1]
    assert [len(chunk) for chunk in blue_mgets] == [500, 6]
    diag = es.state["diagnostics"]
    assert diag["language_probe"] == {"cn": {"must_hit": True}}
    assert diag["retired_from"] == "kifu-search-test-1"
    assert diag["verification"] == {
        "album_count": 1,
        "visible_count": 1,
        "verified_action_ids": 506,
        "duplicate_ids_sha256": canonical_sha256([]),
    }
    assert isinstance(diag["activated_at"], float)
    assert diag["completed_operation_type"] == "sync_ids"
    assert diag["completed_operation_ref"] == {"album_ids": [1]}
    # retain_previous=1 keeps kifu-search-test-1
    assert "kifu-search-test-1" in es.indices

    # Second sync with 0 actions MUST still restore refresh_interval="1s" and prune kifu-search-test-1
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [])
    sync.sync_ids(engine, [])
    blue2 = es.resolve_index()
    assert blue2 not in {"kifu-search-test-1", blue1}
    assert es.index_settings(blue2)["refresh_interval"] == "1s"
    assert es.state["epoch"] == 6
    assert "kifu-search-test-1" not in es.indices
    assert blue1 in es.indices


def test_verification_failure_on_source_mismatch_missing_delete_or_visible_drift_aborts_swap(setup, monkeypatch):
    sync, engine, es = setup
    with engine.begin() as conn:
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=1, player_black="B", player_white="W", sgf_content="(;)", source_path="1.sgf"
            )
        )
    es.put_document("album:1", _album_doc(1)["_source"], index="kifu-search-test-1")

    # (a) _source != want rejects swap
    def corrupt_bulk(target, actions, docs):
        for action in actions:
            tampered = deepcopy(action["_source"])
            tampered["player_black"] = "CORRUPTED"
            docs[action["_id"]] = tampered
        return {"errors": False, "items": [{"index": {"status": 200}} for _ in actions]}

    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [_album_doc(1, player_black="Expected")])
    es.fail_bulk = corrupt_bulk
    with pytest.raises(sync.SearchIndexPending, match="mismatch"):
        sync.sync_ids(engine, [1])
    assert es.resolve_index() == "kifu-search-test-1"
    assert es.state["status"] == "ready"
    es.delete_index(next(name for name in es.indices if name != "kifu-search-test-1"))

    # (b) deleted doc still found rejects swap
    def skip_delete_bulk(target, actions, docs):
        return {"errors": False, "items": [{"delete": {"status": 200}} for _ in actions]}

    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [{"_op_type": "delete", "_id": "album:1"}])
    es.fail_bulk = skip_delete_bulk
    with pytest.raises(sync.SearchIndexPending, match="still present"):
        sync.sync_ids(engine, [1])
    assert es.resolve_index() == "kifu-search-test-1"
    es.delete_index(next(name for name in es.indices if name != "kifu-search-test-1"))

    # (c) pg_synced_before=True rejects when album_count matches but visible_count differs
    es.fail_bulk = False
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [_album_doc(1, visible=True)])
    es.count_override = lambda target, query: 0 if target != "kifu-search-test-1" and "bool" in query else None
    with pytest.raises(sync.SearchIndexPending):
        sync.sync_ids(engine, [1])
    assert es.resolve_index() == "kifu-search-test-1"
    es.count_override = None
    es.delete_index(next(name for name in es.indices if name != "kifu-search-test-1"))

    # (d) pre-existing drift (pg_synced_before=False): green has extra album:99, album:100 not in PG (3 vs 2)
    es.put_document("album:99", _album_doc(99, visible=True)["_source"], index="kifu-search-test-1")
    es.put_document("album:100", _album_doc(100, visible=True)["_source"], index="kifu-search-test-1")
    # Toggle album:1 from visible=True to visible=False AND add album:2 visible=True -> net +1 album, +0 visible
    with engine.begin() as conn:
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=2, player_black="B2", player_white="W2", sgf_content="(;)", source_path="2.sgf"
            )
        )
    monkeypatch.setattr(
        sync,
        "_project_actions",
        lambda conn, scope: [_album_doc(1, visible=False), _album_doc(2, visible=True)],
    )
    # First prove drift fails if visible_count is corrupted
    es.count_override = lambda target, query: 99 if target != "kifu-search-test-1" and "bool" in query else None
    with pytest.raises(sync.SearchIndexPending):
        sync.sync_ids(engine, [1, 2])
    assert es.resolve_index() == "kifu-search-test-1"
    es.delete_index(next(name for name in es.indices if name != "kifu-search-test-1"))

    # Then with accurate counts under pre-existing drift, delta equality passes and swaps!
    es.count_override = None
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    sync.sync_ids(engine, [1, 2])
    new_active = es.resolve_index()
    assert new_active != "kifu-search-test-1"
    assert es.state["diagnostics"]["pg_synced_before"] is False
    assert es.state["diagnostics"]["verification"] == {
        "album_count": 4,
        "visible_count": 3,
        "verified_action_ids": 2,
        "duplicate_ids_sha256": canonical_sha256([]),
    }


def test_activate_transient_timeout_checks_alias_before_failing_and_post_lock_prune_runs_after_unlock(
    setup, tmp_path, monkeypatch, caplog
):
    import logging
    from types import SimpleNamespace

    sync, engine, es = setup
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [])

    # (a) activate raises transient SearchUnavailable AFTER alias already flipped -> confirms via resolve_aliases
    es.fail_activate = "after_swap"
    sync.sync_ids(engine, [])
    first_blue = es.resolve_index()
    assert first_blue != "kifu-search-test-1"
    assert es.state["status"] == "ready"
    assert isinstance(es.state["diagnostics"]["activated_at"], float)

    # (b) activate fails BEFORE alias flipped -> raises SearchIndexPending, active stays first_blue
    es.fail_activate = True
    with pytest.raises(sync.SearchIndexPending):
        sync.sync_ids(engine, [])
    assert es.resolve_index() == first_blue
    unaliased_failed = next(n for n in es.indices if n not in {"kifu-search-test-1", first_blue})
    es.delete_index(unaliased_failed)

    # (c) Post-lock pruning: pg_advisory_unlock and close run BEFORE drain sleep & maintenance delete
    events = []
    sleeps = []
    es.fail_activate = False
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "0")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0.5")
    clock = [time.time() + 1.0]
    monkeypatch.setattr(sync, "time", lambda: clock[0])

    def controlled_sleep(secs):
        sleeps.append(secs)
        events.append(("sleep", secs))
        clock[0] += secs

    monkeypatch.setattr(sync, "sleep", controlled_sleep)

    class FakeResult:
        def scalar_one(self):
            return 0 if events and events[-1] == "count" else True

    class FakeConn:
        invalidated = False
        in_maint = False

        def execution_options(self, **kwargs):
            return self

        def begin(self):
            events.append("begin")

        def execute(self, statement, parameters=None):
            sql = str(statement)
            events.append(("exec", sql))
            return FakeResult()

        def scalar(self, statement):
            return 0

        def exec_driver_sql(self, statement, parameters=None):
            events.append((statement, parameters))
            return FakeResult()

        def commit(self):
            events.append("commit")

        def rollback(self):
            events.append("rollback")

        def invalidate(self):
            self.invalidated = True

        def close(self):
            events.append("close")

    fake_engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=lambda: FakeConn())
    monkeypatch.setattr(sync, "_pg_album_counts", lambda conn: (0, 0))
    monkeypatch.setattr(sync, "_operation_scope", lambda conn, kind, ref: sync.ChangeScope())
    with name_batch._locked_write(fake_engine, search_operation=("sync_ids", {"album_ids": []})):
        events.append("business")

    # Unlock & close of main tx must precede sleep, which must precede maintenance lock & delete
    first_close = events.index("close")
    first_unlock = max(
        i
        for i, item in enumerate(events[:first_close])
        if isinstance(item, tuple) and item[0] == "SELECT pg_advisory_unlock(%s)"
    )
    sleep_idx = next(i for i, item in enumerate(events) if isinstance(item, tuple) and item[0] == "sleep")
    assert first_unlock < first_close < sleep_idx
    assert sleeps and all(0 < s <= 0.5 for s in sleeps)
    assert len(es.indices) == 1

    # (d) Post-swap listing or delete error logs warning without raising SearchIndexPending
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")

    def project_then_fail_list(conn, scope):
        es.fail_list_indices = True
        return []

    monkeypatch.setattr(sync, "_project_actions", project_then_fail_list)
    with caplog.at_level(logging.WARNING, logger=sync.__name__):
        sync.sync_ids(engine, [])  # MUST NOT raise SearchIndexPending!
    assert any("pruning failed" in rec.getMessage() for rec in caplog.records)
    es.fail_list_indices = False
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [])

    caplog.clear()
    es.fail_verify_delete = True
    with caplog.at_level(logging.WARNING, logger=sync.__name__):
        sync.sync_ids(engine, [])  # MUST NOT raise SearchIndexPending!
    assert any("Failed to prune retired search index" in rec.getMessage() for rec in caplog.records)

    # Post-swap _summarize_manual OSError must NOT wrap as SearchIndexPending
    es.fail_verify_delete = False
    path = tmp_path / "manual-import.json"
    ref = sync.prepare_manual_import(path, "f" * 64, [{"source_path": "a.sgf", "old_album_id": None}])
    monkeypatch.setattr(sync, "_summarize_manual", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        with name_batch._locked_write(engine, search_operation=("manual_import", ref)):
            pass
    assert es.state["status"] == "ready"


def test_prune_sorts_by_creation_date_handles_epoch_zero_rebuild_and_drain_zero_retain(setup, monkeypatch):
    sync, engine, es = setup
    now = 1_750_000_100.0
    clock = [now]
    monkeypatch.setattr(sync, "time", lambda: clock[0])
    sleeps = []

    def controlled_sleep(secs):
        sleeps.append(secs)
        clock[0] += secs

    monkeypatch.setattr(sync, "sleep", controlled_sleep)

    # Build history:
    # 1. old_pre_rebuild: epoch=42, creation=1750000001000, activated_at=now-90
    # 2. rebuilt_epoch_0: epoch=0, creation=1750000050000, activated_at=now-40 (was replaced by active at now-1)
    # 3. active: epoch=1, creation=1750000099000, activated_at=now-1
    # 4. newer_cli_build: epoch=0, creation=1750000105000, build_kind="cli_build", unactivated -> MUST NOT be pruned!
    old_idx = "kifu-search-old-e42"
    rebuilt_idx = "kifu-search-rebuilt-e0"
    active_idx = "kifu-search-active-e1"
    cli_build_idx = "kifu-search-cli-new"

    es.indices.clear()
    es.create_index(old_idx, creation_date_ms=1_750_000_001_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 42,
            "target_index": old_idx,
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"activated_at": now - 90.0},
        },
        index=old_idx,
    )
    es.create_index(rebuilt_idx, creation_date_ms=1_750_000_050_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 0,
            "target_index": rebuilt_idx,
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"activated_at": now - 40.0},
        },
        index=rebuilt_idx,
    )
    es.create_index(active_idx, creation_date_ms=1_750_000_099_000)
    es.indices[active_idx]["aliases"] = {"kifu-search": {}}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 1,
            "target_index": active_idx,
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"activated_at": now - 1.0, "retired_from": rebuilt_idx},
        },
        index=active_idx,
    )
    es.create_index(cli_build_idx, creation_date_ms=1_750_000_105_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 0,
            "target_index": cli_build_idx,
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"build_kind": "cli_build"},
        },
        index=cli_build_idx,
    )

    # retain_previous=1 keeps epoch=0 rebuilt_idx and deletes epoch=42 old_idx (successor rebuilt_idx activated at now-40 -> drained > 10s -> 0 sleep)
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")
    deleted = sync.prune_after_sync(
        {"active_index": active_idx, "just_retired": rebuilt_idx, "just_retired_at": now - 1.0},
        client=es,
        engine=engine,
    )
    assert deleted == [old_idx]
    assert sleeps == []
    assert rebuilt_idx in es.indices
    assert cli_build_idx in es.indices
    assert old_idx not in es.indices

    # retain_previous=0 deletes rebuilt_idx after sleeping remaining 9.0s relative to just_retired_at (now-1.0), still keeps cli_build_idx
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "0")
    deleted2 = sync.prune_after_sync(
        {"active_index": active_idx, "just_retired": rebuilt_idx, "just_retired_at": now - 1.0},
        client=es,
        engine=engine,
    )
    assert deleted2 == [rebuilt_idx]
    assert sleeps == [9.0]
    assert rebuilt_idx not in es.indices
    assert cli_build_idx in es.indices

    # Conservative fallback when successor has no activated_at: sleeps full drain_seconds
    sleeps.clear()
    orphan_idx = "kifu-search-orphan-preupgrade"
    es.create_index(orphan_idx, creation_date_ms=1_750_000_000_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 0,
            "target_index": orphan_idx,
            "operation_type": None,
            "operation_ref": None,
        },
        index=orphan_idx,
    )
    es.state["diagnostics"].pop("activated_at", None)
    deleted3 = sync.prune_after_sync({"active_index": active_idx}, client=es, engine=engine)
    assert deleted3 == [orphan_idx]
    assert sleeps == [10.0]


def test_crash_recovery_covers_aborted_clone_pre_swap_ready_manual_import_multiple_unaliased_and_all_journal_kinds(
    setup, tmp_path, monkeypatch
):
    from katrain.web.core.models_db import KifuEventSelectionBatch

    sync, engine, es = setup
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [])

    # (a) Crashed clone (target_index == green != idx), missing sync-state, & building
    es.clone_index("kifu-search-test-1", "kifu-search-aborted-clone")  # target_index still kifu-search-test-1!
    es.create_index("kifu-search-missing-state")
    es.create_index("kifu-search-building")
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "building",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 0,
            "target_index": "kifu-search-building",
            "operation_type": None,
            "operation_ref": None,
        },
        index="kifu-search-building",
    )
    # (d) blocks.write=True left on green
    es.update_settings({"blocks.write": True}, index="kifu-search-test-1")

    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 4}
    assert list(es.indices) == ["kifu-search-test-1"]
    assert es.ensure_writable("kifu-search-test-1") is False

    # 503 with active recovery must fail closed instead of deleting
    es.create_index("kifu-search-active-rec", recovery={"kifu-search-active-rec": {"shards": [{"stage": "TRANSLOG"}]}})
    es.indices["kifu-search-active-rec"]["fail_get_status"] = 503
    with pytest.raises(sync.SearchIndexPending):
        sync.recover_pending(engine)
    assert "kifu-search-active-rec" in es.indices
    del es.indices["kifu-search-active-rec"]

    # (b) Crash right after blue marked "ready" BEFORE activate (with manual_import)
    manual_path = tmp_path / "manual-ready.json"
    manual_ref = sync.prepare_manual_import(manual_path, "c" * 64, [{"source_path": "p.sgf", "old_album_id": None}])
    _seed_pending_candidate(
        es,
        "kifu-search-ready-preswap",
        epoch=5,
        status="ready",
        extra_diagnostics={
            "retired_from": "kifu-search-test-1",
            "completed_operation_type": "manual_import",
            "completed_operation_ref": manual_ref,
            "verification": {"album_count": 0, "visible_count": 0, "verified_action_ids": 0},
        },
    )
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 5}
    assert es.resolve_index() == "kifu-search-ready-preswap"
    assert json.loads(manual_path.read_text())["status"] == "repaired"
    # Second recover_pending is idempotent when green has completed_operation_type="manual_import" and sidecar is repaired
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 5}

    # Crash right AFTER activate before _summarize_manual (sidecar still "pending")
    manual_path2 = tmp_path / "manual-postswap.json"
    manual_ref2 = sync.prepare_manual_import(manual_path2, "d" * 64, [{"source_path": "q.sgf", "old_album_id": None}])
    es.state["diagnostics"]["completed_operation_type"] = "manual_import"
    es.state["diagnostics"]["completed_operation_ref"] = manual_ref2
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 5}
    assert json.loads(manual_path2.read_text())["status"] == "repaired"

    # (c) Simultaneous [aborted_clone, retired_pre_rebuild, pending_committed] with zero loop 404
    active_now = es.resolve_index()
    es.clone_index(active_now, "kifu-search-aborted-2")
    es.create_index("kifu-search-retired-ancient", creation_date_ms=1_600_000_000_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 99,
            "target_index": "kifu-search-retired-ancient",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"activated_at": 1_600_000_000.0},
        },
        index="kifu-search-retired-ancient",
    )
    _seed_pending_candidate(
        es,
        "kifu-search-pending-committed",
        epoch=6,
        operation_type="sync_ids",
        operation_ref={"album_ids": []},
        source_index=active_now,
        source_epoch=5,
    )
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 6}
    assert es.resolve_index() == "kifu-search-pending-committed"
    assert "kifu-search-aborted-2" not in es.indices
    assert "kifu-search-retired-ancient" not in es.indices
    assert active_now in es.indices  # retained as previous (retain=1)

    # (f) Divergent lineage (source_index, source_epoch, or unrecognized newer ready) refuses silent overwrite
    _seed_pending_candidate(
        es,
        "kifu-search-divergent",
        epoch=7,
        operation_type="sync_ids",
        operation_ref={"album_ids": []},
        source_index="kifu-search-other-green",
        source_epoch=6,
        clone_from="kifu-search-pending-committed",
    )
    with pytest.raises(sync.SearchIndexPending, match="diverges"):
        sync.recover_pending(engine)
    es.delete_index("kifu-search-divergent")

    _seed_pending_candidate(
        es,
        "kifu-search-divergent-epoch",
        epoch=7,
        operation_type="sync_ids",
        operation_ref={"album_ids": []},
        source_index="kifu-search-pending-committed",
        source_epoch=99,
    )
    with pytest.raises(sync.SearchIndexPending, match="diverges"):
        sync.recover_pending(engine)
    es.delete_index("kifu-search-divergent-epoch")

    _seed_pending_candidate(
        es,
        "kifu-search-divergent-ready",
        epoch=7,
        status="ready",
        source_index="kifu-search-pending-committed",
        source_epoch=99,
    )
    with pytest.raises(sync.SearchIndexPending, match="unrecognized"):
        sync.recover_pending(engine)
    es.delete_index("kifu-search-divergent-ready")

    # Newer cli_build never blocks recover_pending
    es.create_index("kifu-search-cli-future", creation_date_ms=es.creation_date("kifu-search-pending-committed") + 1000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 0,
            "target_index": "kifu-search-cli-future",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"build_kind": "cli_build"},
        },
        index="kifu-search-cli-future",
    )
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 6}
    assert "kifu-search-cli-future" in es.indices

    # (e) Native journal outcomes for all supported kinds
    with engine.begin() as conn:
        reg_id = conn.execute(
            KifuNameSourceRegistry.__table__.insert().values(version="v1", sha256="1" * 64, registry={})
        ).inserted_primary_key[0]
        name_bundle = {"n": 1}
        name_sha = canonical_sha256(name_bundle)
        dup_plan = {"d": 1}
        dup_sha = canonical_sha256(dup_plan)
        manifest_sha = canonical_sha256({"m": 1})
        event_bundle = {"e": 1}
        event_sha = canonical_sha256(event_bundle)
        conn.execute(
            KifuNameBatch.__table__.insert().values(
                id=101,
                bundle_sha256=name_sha,
                inventory_sha256="2" * 64,
                source_registry_id=reg_id,
                reviewed_artifact={"bundle": name_bundle},
                status="applied",
            )
        )
        conn.execute(
            KifuNameBatch.__table__.insert().values(
                id=102,
                bundle_sha256=dup_sha,
                inventory_sha256="2" * 64,
                source_registry_id=reg_id,
                reviewed_artifact={"plan": dup_plan},
                status="applied",
            )
        )
        conn.execute(
            KifuNameBatch.__table__.insert().values(
                id=103,
                bundle_sha256=manifest_sha,
                inventory_sha256="2" * 64,
                source_registry_id=reg_id,
                reviewed_artifact={"manifest_sha256": manifest_sha, "publication_key": "pub-k"},
                status="applied",
            )
        )
        conn.execute(
            KifuEventSelectionBatch.__table__.insert().values(
                id=201,
                bundle_sha256=event_sha,
                member_set_sha256="3" * 64,
                reviewed_artifact={"bundle": event_bundle},
                producer_id="prod",
                reviewer_id="rev",
                reviewed_at=datetime.now(timezone.utc),
                status="applied",
            )
        )

    with engine.connect() as conn:
        assert sync._operation_outcome(conn, "name_apply", {"bundle_sha256": name_sha}) == "committed"
        assert sync._operation_outcome(conn, "name_apply", {"bundle_sha256": "f" * 64}) == "not_committed"
        assert sync._operation_outcome(conn, "duplicate_apply", {"bundle_sha256": dup_sha}) == "committed"
        assert sync._operation_outcome(conn, "duplicate_apply", {"bundle_sha256": "f" * 64}) == "not_committed"
        assert (
            sync._operation_outcome(
                conn, "catalog_publish", {"manifest_sha256": manifest_sha, "publication_key": "pub-k"}
            )
            == "committed"
        )
        assert (
            sync._operation_outcome(conn, "catalog_publish", {"manifest_sha256": "f" * 64, "publication_key": "pub-k"})
            == "not_committed"
        )
        assert sync._operation_outcome(conn, "event_apply", {"bundle_sha256": event_sha}) == "committed"
        assert sync._operation_outcome(conn, "event_apply", {"bundle_sha256": "f" * 64}) == "not_committed"
        assert sync._operation_outcome(conn, "sync_batch", {"batch_id": 101}) == "committed"
        assert sync._operation_outcome(conn, "sync_batch", {"batch_id": 999999}) == "unknown"
        assert sync._operation_outcome(conn, "sync_event_batch", {"batch_id": 201}) == "committed"
        assert sync._operation_outcome(conn, "sync_event_batch", {"batch_id": 999999}) == "unknown"
        assert sync._operation_outcome(conn, "sync_ids", {"album_ids": []}) == "committed"
        assert sync._operation_outcome(conn, "sync_ids", {"album_ids": [1, 2]}) == "committed"


def test_consecutive_shared_record_manual_imports_cancel_and_recovery_never_wedge(setup, tmp_path, monkeypatch):
    sync, engine, es = setup
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    manual_path = tmp_path / "manual-import.json"

    # Chunk 1 succeeds: active green holds ref_1, manual-import.json is "repaired" for ref_1
    ref_1 = sync.prepare_manual_import(manual_path, "1" * 64, [{"source_path": "c1.sgf", "old_album_id": None}])
    with name_batch._locked_write(engine, search_operation=("manual_import", ref_1)) as conn:
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=101, player_black="B1", player_white="W1", sgf_content="(;)", source_path="c1.sgf"
            )
        )
    assert json.loads(manual_path.read_text())["input_sha256"] == "1" * 64
    assert json.loads(manual_path.read_text())["status"] == "repaired"
    assert es.state["diagnostics"]["completed_operation_ref"] == ref_1

    # Chunk 2 reuses the SAME manual_path (ref_2 pending on disk while green still holds ref_1) -> must NOT wedge!
    ref_2 = sync.prepare_manual_import(manual_path, "2" * 64, [{"source_path": "c2.sgf", "old_album_id": None}])
    with name_batch._locked_write(engine, search_operation=("manual_import", ref_2)) as conn:
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=102, player_black="B2", player_white="W2", sgf_content="(;)", source_path="c2.sgf"
            )
        )
    summary_2 = json.loads(manual_path.read_text())
    assert summary_2["status"] == "repaired"
    assert summary_2["input_sha256"] == "2" * 64
    assert es.state["diagnostics"]["completed_operation_ref"] == ref_2
    epoch_after_c2 = es.state["epoch"]

    # Chunk 3 reuses the SAME manual_path (ref_3), rolls back in PG -> cancel_sync repairs ref_3;
    # subsequent recover_pending sees green holding ref_2 while disk has repaired ref_3 -> must NOT wedge!
    ref_3 = sync.prepare_manual_import(manual_path, "3" * 64, [{"source_path": "c3.sgf", "old_album_id": None}])
    with pytest.raises(ValueError, match="abort chunk 3"):
        with name_batch._locked_write(engine, search_operation=("manual_import", ref_3)) as conn:
            conn.execute(
                KifuAlbum.__table__.insert().values(
                    id=103, player_black="B3", player_white="W3", sgf_content="(;)", source_path="c3.sgf"
                )
            )
            raise ValueError("abort chunk 3")
    assert es.state["epoch"] == epoch_after_c2
    assert json.loads(manual_path.read_text())["status"] == "repaired"
    assert json.loads(manual_path.read_text())["input_sha256"] == "3" * 64
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": epoch_after_c2}

    # Chunk 4 reuses the SAME manual_path (ref_4), fails ES bulk -> repair_manual_import recovers & avoids duplicate finalize
    ref_4 = sync.prepare_manual_import(manual_path, "4" * 64, [{"source_path": "c4.sgf", "old_album_id": None}])
    es.fail_bulk = True
    with pytest.raises(sync.SearchIndexPending):
        with name_batch._locked_write(engine, search_operation=("manual_import", ref_4)) as conn:
            conn.execute(
                KifuAlbum.__table__.insert().values(
                    id=104, player_black="B4", player_white="W4", sgf_content="(;)", source_path="c4.sgf"
                )
            )
    es.fail_bulk = False

    finalize_calls = []
    orig_finalize = sync._finalize_manual_if_pending

    def spy_finalize(conn, ref, *, scope=None, allow_superseded=False):
        finalize_calls.append((ref.get("record_sha256"), allow_superseded))
        return orig_finalize(conn, ref, scope=scope, allow_superseded=allow_superseded)

    monkeypatch.setattr(sync, "_finalize_manual_if_pending", spy_finalize)
    assert sync.repair_manual_import(engine, manual_path) == {"status": "repaired", "original_import_status": "unknown"}
    assert finalize_calls == [(ref_4["record_sha256"], False)]
    summary_4 = json.loads(manual_path.read_text())
    assert summary_4["status"] == "repaired"
    assert summary_4["input_sha256"] == "4" * 64
    assert es.state["diagnostics"]["completed_operation_ref"] == ref_4

    # Tampered on-disk file still raises ValueError even when green has a historical manual_import ref
    monkeypatch.setattr(sync, "_finalize_manual_if_pending", orig_finalize)
    manual_path.write_text(json.dumps({"version": 1, "status": "bogus"}))
    with pytest.raises(ValueError, match="changed"):
        sync.recover_pending(engine)


def test_inspect_candidate_503_with_empty_recovery_fails_closed_and_preserves_pending_candidate(setup):
    sync, engine, es = setup
    for idx_name, rec in (
        ("kifu-search-503-empty-rec", {}),
        ("kifu-search-503-empty-shards", {"kifu-search-503-empty-shards": {"shards": []}}),
    ):
        _seed_pending_candidate(
            es,
            idx_name,
            epoch=5,
            operation_type="sync_ids",
            operation_ref={"album_ids": []},
            source_index="kifu-search-test-1",
            source_epoch=4,
        )
        es.indices[idx_name]["recovery"] = rec
        es.indices[idx_name]["fail_get_status"] = 503
        with pytest.raises(sync.SearchIndexPending):
            sync.recover_pending(engine)
        assert idx_name in es.indices
        assert es.indices[idx_name]["docs"]["sync-state"]["status"] == "pending"
        es.delete_index(idx_name)


def test_prune_never_deletes_unactivated_ready_successor_and_aborts_if_reactivated_during_sleep(setup, monkeypatch):
    sync, engine, es = setup
    now = 1_750_000_500.0
    clock = [now]
    monkeypatch.setattr(sync, "time", lambda: clock[0])
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "0")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")

    # (a) Crashed pre-swap "ready" candidate (epoch > active.epoch, no activated_at, build_kind != cli_build)
    # MUST NEVER be collected or deleted even with retain_previous=0
    active_idx = "kifu-search-test-1"
    es.state["diagnostics"] = {"activated_at": now - 30.0}
    preswap_idx = "kifu-search-preswap-ready"
    _seed_pending_candidate(
        es,
        preswap_idx,
        epoch=5,
        status="ready",
        source_index=active_idx,
        source_epoch=4,
        extra_diagnostics={"verification": {"album_count": 0, "visible_count": 0, "verified_action_ids": 0}},
    )
    deleted_a = sync.prune_after_sync({"active_index": active_idx}, client=es, engine=engine)
    assert deleted_a == []
    assert preswap_idx in es.indices
    es.delete_index(preswap_idx)

    # (b) Older retired g0 starts with retired_at = now - 5.0 -> sleeps 5.0s;
    # during sleep, g0 is re-activated and re-retired by g2 at now + 3.0 (fresh age = 2.0s < 10.0s) -> ABORT delete!
    g0_idx = "kifu-search-g0-retired"
    g2_idx = "kifu-search-g2-newer"
    es.create_index(g0_idx, creation_date_ms=1_750_000_001_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 3,
            "target_index": g0_idx,
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"activated_at": now - 30.0},
        },
        index=g0_idx,
    )
    es.state["diagnostics"] = {"activated_at": now - 5.0, "retired_from": g0_idx}

    def reactivate_and_reretire_during_sleep(secs):
        clock[0] += secs
        # g0 was reactivated at now+2.0 and re-retired by g2 at now+3.0 (clock[0] is now+5.0 -> age 2.0 < 10.0)
        es.indices[g0_idx]["docs"]["sync-state"]["epoch"] = 5
        es.indices[g0_idx]["docs"]["sync-state"]["diagnostics"]["activated_at"] = now + 2.0
        es.create_index(g2_idx, creation_date_ms=1_750_000_600_000)
        es.put_document(
            "sync-state",
            {
                "doc_kind": "sync_state",
                "status": "ready",
                "schema_version": "kifu-search-v1",
                "strict_mode": False,
                "epoch": 6,
                "target_index": g2_idx,
                "operation_type": None,
                "operation_ref": None,
                "diagnostics": {"activated_at": now + 3.0, "retired_from": g0_idx},
            },
            index=g2_idx,
        )
        es.indices[active_idx]["aliases"].pop(es.alias, None)
        es.indices[g2_idx]["aliases"][es.alias] = {}

    monkeypatch.setattr(sync, "sleep", reactivate_and_reretire_during_sleep)
    deleted_b = sync.prune_after_sync(
        {"active_index": active_idx, "just_retired": g0_idx, "just_retired_at": now - 5.0},
        client=es,
        engine=engine,
    )
    assert g0_idx not in deleted_b
    assert g0_idx in es.indices


def test_prepare_manual_import_consecutive_identical_inputs_produce_distinct_runs(setup, tmp_path, monkeypatch):
    sync, engine, es = setup
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    manual_path = tmp_path / "manual-identical.json"
    source_keys = [{"source_path": "identical.sgf", "old_album_id": None}]

    # Run 1 succeeds
    ref_1 = sync.prepare_manual_import(manual_path, "a" * 64, source_keys)
    with name_batch._locked_write(engine, search_operation=("manual_import", ref_1)) as conn:
        conn.execute(
            KifuAlbum.__table__.insert().values(
                id=201, player_black="B", player_white="W", sgf_content="(;)", source_path="identical.sgf"
            )
        )
    assert json.loads(manual_path.read_text())["status"] == "repaired"

    # Run 2 with IDENTICAL path, input_sha256, source_paths MUST get a distinct record_sha256
    ref_2 = sync.prepare_manual_import(manual_path, "a" * 64, source_keys)
    assert ref_2["record_sha256"] != ref_1["record_sha256"]

    # Simulate Run 2 interrupted before completion (pending candidate + pending file on disk)
    es.fail_bulk = True
    with pytest.raises(sync.SearchIndexPending):
        with name_batch._locked_write(engine, search_operation=("manual_import", ref_2)):
            pass
    es.fail_bulk = False
    assert json.loads(manual_path.read_text())["status"] == "pending"

    # Even if we check green's superseded ref_1 directly, it MUST NOT falsely mark Run 2's pending file as repaired!
    with engine.connect() as conn:
        assert sync._finalize_manual_if_pending(conn, ref_1, allow_superseded=True) is False
    assert json.loads(manual_path.read_text())["status"] == "pending"
    assert json.loads(manual_path.read_text())["record_sha256"] == ref_2["record_sha256"]

    # recover_pending repairs Run 2 cleanly
    assert sync.recover_pending(engine)["status"] == "ready"
    summary_2 = json.loads(manual_path.read_text())
    assert summary_2["status"] == "repaired"
    assert summary_2["record_sha256"] == ref_2["record_sha256"]


def test_reconcile_cleans_unaliased_superseded_candidates_after_cli_replace_and_ignores_retired_multigen(
    setup, monkeypatch
):
    sync, engine, es = setup
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "2")
    monkeypatch.setattr(sync, "sleep", lambda secs: None)
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [])

    # Active green is a verified cli_build replacement with retired_from="kifu-search-old-a"
    es.indices.clear()
    es.create_index("kifu-search-old-a", creation_date_ms=1_750_000_001_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 4,
            "target_index": "kifu-search-old-a",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {},
        },
        index="kifu-search-old-a",
    )
    _seed_pending_candidate(
        es,
        "kifu-search-b-pend",
        epoch=5,
        operation_type="sync_ids",
        operation_ref={"album_ids": []},
        source_index="kifu-search-old-a",
        source_epoch=4,
    )
    es.indices["kifu-search-b-pend"]["settings"]["index"]["creation_date"] = "1750000002000"
    _seed_pending_candidate(
        es,
        "kifu-search-b-ready",
        epoch=5,
        status="ready",
        source_index="kifu-search-old-a",
        source_epoch=4,
    )
    es.indices["kifu-search-b-ready"]["settings"]["index"]["creation_date"] = "1750000003000"

    green_idx = "kifu-search-c-cli"
    es.create_index(green_idx, creation_date_ms=1_750_000_010_000)
    es.indices[green_idx]["aliases"][es.alias] = {}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 6,
            "target_index": green_idx,
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {
                "build_kind": "cli_build",
                "retired_from": "kifu-search-old-a",
                "activated_at": 1_750_000_010.0,
            },
        },
        index=green_idx,
    )

    # Multi-generation already-retired index created AFTER green_creation_ms (e.g. rollback onto earlier cli_build)
    es.create_index("kifu-search-multigen-retired", creation_date_ms=1_750_000_020_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 5,
            "target_index": "kifu-search-multigen-retired",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"activated_at": 1_750_000_020.0},
        },
        index="kifu-search-multigen-retired",
    )

    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 6}
    assert "kifu-search-b-pend" not in es.indices
    assert "kifu-search-b-ready" not in es.indices
    assert "kifu-search-old-a" in es.indices
    assert "kifu-search-multigen-retired" in es.indices

    # Fail-closed bounds must remain intact:
    # 1. outcome == "unknown" still raises SearchIndexPending
    _seed_pending_candidate(
        es,
        "kifu-search-unknown-older",
        epoch=5,
        operation_type="unknown_op",
        operation_ref={"x": 1},
        source_index="kifu-search-old-a",
        source_epoch=4,
    )
    es.indices["kifu-search-unknown-older"]["settings"]["index"]["creation_date"] = "1750000004000"
    with pytest.raises(sync.SearchIndexPending, match="unresolved"):
        sync.recover_pending(engine)
    es.delete_index("kifu-search-unknown-older")

    # 2. committed pending created AFTER green still raises SearchIndexPending
    _seed_pending_candidate(
        es,
        "kifu-search-future-pend",
        epoch=5,
        operation_type="sync_ids",
        operation_ref={"album_ids": []},
        source_index="kifu-search-old-a",
        source_epoch=4,
    )
    es.indices["kifu-search-future-pend"]["settings"]["index"]["creation_date"] = "1750000030000"
    with pytest.raises(sync.SearchIndexPending, match="diverges"):
        sync.recover_pending(engine)
    es.delete_index("kifu-search-future-pend")

    # 3. unactivated ready created AFTER green still raises SearchIndexPending
    _seed_pending_candidate(
        es,
        "kifu-search-future-ready",
        epoch=5,
        status="ready",
        source_index="kifu-search-old-a",
        source_epoch=4,
    )
    es.indices["kifu-search-future-ready"]["settings"]["index"]["creation_date"] = "1750000030000"
    with pytest.raises(sync.SearchIndexPending, match="unrecognized"):
        sync.recover_pending(engine)
    es.delete_index("kifu-search-future-ready")

    # 4. non-cli_build active index still raises on divergent older pending candidate
    es.state["diagnostics"].pop("build_kind")
    _seed_pending_candidate(
        es,
        "kifu-search-noncli-div",
        epoch=5,
        operation_type="sync_ids",
        operation_ref={"album_ids": []},
        source_index="kifu-search-old-a",
        source_epoch=4,
    )
    es.indices["kifu-search-noncli-div"]["settings"]["index"]["creation_date"] = "1750000004000"
    with pytest.raises(sync.SearchIndexPending, match="diverges"):
        sync.recover_pending(engine)
    es.delete_index("kifu-search-noncli-div")


def test_prune_aborts_if_reactivated_and_reretired_without_activated_at_via_epoch_check(setup, monkeypatch):
    sync, engine, es = setup
    now = 1_750_000_500.0
    clock = [now]
    monkeypatch.setattr(sync, "time", lambda: clock[0])
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "0")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")

    g0_idx = "kifu-search-g0-no-stamp"
    active_idx = "kifu-search-test-1"

    es.create_index(g0_idx, creation_date_ms=1_750_000_001_000)
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 3,
            "target_index": g0_idx,
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {},
        },
        index=g0_idx,
    )
    # Active index also has NO activated_at (e.g. previous _stamp_activated_at failed), so prune uses plan_now
    es.state["diagnostics"] = {"retired_from": g0_idx}

    def reactivate_and_reretire_without_activated_at(secs):
        clock[0] += secs
        # During the 10s sleep, g0 was rolled back to (epoch=5) and active_idx was re-activated (epoch=6),
        # both with failed _stamp_activated_at (activated_at remains absent on both!).
        es.indices[g0_idx]["docs"]["sync-state"]["epoch"] = 5
        es.state["epoch"] = 6
        es.state["diagnostics"] = {"retired_from": g0_idx}

    monkeypatch.setattr(sync, "sleep", reactivate_and_reretire_without_activated_at)
    deleted = sync.prune_after_sync(
        {"active_index": active_idx},
        client=es,
        engine=engine,
    )
    assert g0_idx not in deleted
    assert g0_idx in es.indices


def test_prune_contextless_sorts_and_times_by_successor_retirement_chain(setup, monkeypatch):
    sync, engine, es = setup
    now = 1_750_000_500.0
    clock = [now]
    sleeps = []
    monkeypatch.setattr(sync, "time", lambda: clock[0])

    def tracked_sleep(secs):
        sleeps.append(secs)
        clock[0] += secs

    monkeypatch.setattr(sync, "sleep", tracked_sleep)

    es.indices.clear()
    # A unstamped (creation=now-300, epoch=6), B (creation=now-60, epoch=5, activated_at=now-30),
    # C active (creation=now-1, epoch=7, retired_from=A, activated_at=now).
    es.create_index("kifu-search-a", creation_date_ms=int((now - 300.0) * 1000))
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 6,
            "target_index": "kifu-search-a",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {},
        },
        index="kifu-search-a",
    )
    es.create_index("kifu-search-b", creation_date_ms=int((now - 60.0) * 1000))
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 5,
            "target_index": "kifu-search-b",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"activated_at": now - 30.0},
        },
        index="kifu-search-b",
    )
    es.create_index("kifu-search-c", creation_date_ms=int((now - 1.0) * 1000))
    es.indices["kifu-search-c"]["aliases"][es.alias] = {}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 7,
            "target_index": "kifu-search-c",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {"retired_from": "kifu-search-a", "activated_at": now},
        },
        index="kifu-search-c",
    )

    # With retain_previous=1, drain=10: B (unchained, activated_at=now-30) is deleted without sleep; A is KEPT!
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")
    deleted = sync.prune_after_sync({"active_index": "kifu-search-c"}, client=es, engine=engine)
    assert deleted == ["kifu-search-b"]
    assert "kifu-search-a" in es.indices
    assert "kifu-search-b" not in es.indices
    assert sleeps == []

    # With retain_previous=0, drain=10: A drains full 10.0s before deletion!
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "0")
    deleted_a = sync.prune_after_sync({"active_index": "kifu-search-c"}, client=es, engine=engine)
    assert deleted_a == ["kifu-search-a"]
    assert "kifu-search-a" not in es.indices
    assert sleeps == [10.0]


def test_ready_blue_propagates_retired_history_and_strips_on_pending(setup, monkeypatch):
    sync, engine, es = setup
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "0")
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "3")
    monkeypatch.setattr(sync, "_project_actions", lambda conn, scope: [])

    es.state["diagnostics"] = {
        "retired_from": "kifu-search-prev-1",
        "retired_history": ["kifu-search-prev-1", "kifu-search-prev-0"],
        "superseded_before_ts": 1_750_000_000.0,
        "superseded_indices": ["kifu-search-stale-orphan"],
    }
    observed_pending_diag = []
    orig_project = sync._project_actions

    def inspect_pending(conn, scope):
        blue = es.blue_state()
        observed_pending_diag.append(dict(blue["diagnostics"]))
        return orig_project(conn, scope)

    monkeypatch.setattr(sync, "_project_actions", inspect_pending)
    sync.sync_ids(engine, [])
    assert observed_pending_diag
    assert "retired_from" not in observed_pending_diag[0]
    assert "retired_history" not in observed_pending_diag[0]
    assert "superseded_before_ts" not in observed_pending_diag[0]
    assert "superseded_indices" not in observed_pending_diag[0]
    assert es.state["diagnostics"]["retired_from"] == "kifu-search-test-1"
    assert es.state["diagnostics"]["retired_history"] == [
        "kifu-search-test-1",
        "kifu-search-prev-1",
        "kifu-search-prev-0",
    ]

    # Also verify _reconcile_unaliased_candidates BFS traces C -> A via C's retired_history even in a B -> C -> B cycle
    now = 1_750_000_500.0
    es.indices.clear()
    es.create_index("kifu-search-a", creation_date_ms=int((now - 100.0) * 1000))
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 1,
            "target_index": "kifu-search-a",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {},
        },
        index="kifu-search-a",
    )
    es.create_index("kifu-search-c", creation_date_ms=int((now - 20.0) * 1000))
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 3,
            "target_index": "kifu-search-c",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {
                "retired_from": "kifu-search-b",
                "retired_history": ["kifu-search-b", "kifu-search-a"],
                "activated_at": now - 20.0,
            },
        },
        index="kifu-search-c",
    )
    es.create_index("kifu-search-b", creation_date_ms=int((now - 50.0) * 1000))
    es.indices["kifu-search-b"]["aliases"][es.alias] = {}
    es.put_document(
        "sync-state",
        {
            "doc_kind": "sync_state",
            "status": "ready",
            "schema_version": "kifu-search-v1",
            "strict_mode": False,
            "epoch": 4,
            "target_index": "kifu-search-b",
            "operation_type": None,
            "operation_ref": None,
            "diagnostics": {
                "build_kind": "cli_build",
                "retired_from": "kifu-search-c",
                "superseded_before_ts": now,
                "activated_at": now,
            },
        },
        index="kifu-search-b",
    )
    assert sync.recover_pending(engine) == {"status": "ready", "epoch": 4}
    assert "kifu-search-a" in es.indices
    assert "kifu-search-c" in es.indices


def test_prune_contextless_drains_when_successor_lacks_activated_at_and_across_rollback_cycles(setup, monkeypatch):
    sync, engine, es = setup
    now = 1_750_001_000.0
    clock = [now]
    sleeps = []
    monkeypatch.setattr(sync, "time", lambda: clock[0])

    def fake_sleep(secs):
        sleeps.append(secs)
        clock[0] += secs

    monkeypatch.setattr(sync, "sleep", fake_sleep)
    monkeypatch.setenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1")
    monkeypatch.setenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0")

    # Scenario 1: A -> B (unstamped, retired A 1s ago) -> C (active at now).
    # Even though A started at now - 600, B lacks activated_at, so A must drain full 10.0s!
    es.indices.clear()
    for idx, created, epoch, diag, active in [
        ("kifu-search-a", now - 700.0, 1, {"activated_at": now - 600.0}, False),
        ("kifu-search-b", now - 2.0, 2, {"retired_from": "kifu-search-a"}, False),
        ("kifu-search-c", now - 1.0, 3, {"retired_from": "kifu-search-b", "activated_at": now}, True),
        # Unactivated non-chain orphan pointing retired_from=A must NOT impersonate A's successor
        ("kifu-search-fake", now - 50.0, 1, {"retired_from": "kifu-search-a"}, False),
    ]:
        es.create_index(idx, creation_date_ms=int(created * 1000))
        if active:
            es.indices[idx]["aliases"][es.alias] = {}
        es.put_document(
            "sync-state",
            {
                "doc_kind": "sync_state",
                "status": "ready",
                "schema_version": "kifu-search-v1",
                "strict_mode": False,
                "epoch": epoch,
                "target_index": idx,
                "operation_type": None,
                "operation_ref": None,
                "diagnostics": diag,
            },
            index=idx,
        )
    deleted = sync.prune_after_sync({"active_index": "kifu-search-c"}, client=es, engine=engine)
    assert "kifu-search-a" in deleted
    assert sleeps == [10.0]

    # Scenario 2: Rollback cycle A -> B -> C -> B (A not in retired_by because B.retired_from=C,
    # A is in chain_depth with activated_at=now - 3600). Pruning A must drain full 10.0s!
    clock[0] = now
    sleeps.clear()
    es.indices.clear()
    for idx, created, epoch, diag, active in [
        ("kifu-search-a", now - 3700.0, 1, {"activated_at": now - 3600.0}, False),
        ("kifu-search-c", now - 2.0, 3, {"retired_from": "kifu-search-b", "activated_at": now - 1.0}, False),
        (
            "kifu-search-b",
            now - 3.0,
            4,
            {
                "retired_from": "kifu-search-c",
                "retired_history": ["kifu-search-c", "kifu-search-a"],
                "activated_at": now,
            },
            True,
        ),
    ]:
        es.create_index(idx, creation_date_ms=int(created * 1000))
        if active:
            es.indices[idx]["aliases"][es.alias] = {}
        es.put_document(
            "sync-state",
            {
                "doc_kind": "sync_state",
                "status": "ready",
                "schema_version": "kifu-search-v1",
                "strict_mode": False,
                "epoch": epoch,
                "target_index": idx,
                "operation_type": None,
                "operation_ref": None,
                "diagnostics": diag,
            },
            index=idx,
        )
    deleted_cycle = sync.prune_after_sync({"active_index": "kifu-search-b"}, client=es, engine=engine)
    assert deleted_cycle == ["kifu-search-a"]
    assert sleeps == [10.0]

    # Scenario 3: A -> B -> A -> C -> D -> C where B's deletion failed earlier and C.retired_from=D
    # overwrote C.retired_from=A. B (epoch=2, activated_at=now-30) still has retired_from=A, while A
    # was re-activated at epoch=3, activated_at=now-20 (> B!). A must drain full 10.0s, NOT now-30!
    clock[0] = now
    sleeps.clear()
    es.indices.clear()
    for idx, created, epoch, diag, active in [
        ("kifu-search-b", now - 40.0, 2, {"retired_from": "kifu-search-a", "activated_at": now - 30.0}, False),
        ("kifu-search-a", now - 50.0, 3, {"retired_from": "kifu-search-b", "activated_at": now - 20.0}, False),
        ("kifu-search-d", now - 5.0, 5, {"retired_from": "kifu-search-c", "activated_at": now - 2.0}, False),
        (
            "kifu-search-c",
            now - 10.0,
            6,
            {
                "retired_from": "kifu-search-d",
                "retired_history": ["kifu-search-d", "kifu-search-a", "kifu-search-b"],
                "activated_at": now,
            },
            True,
        ),
    ]:
        es.create_index(idx, creation_date_ms=int(created * 1000))
        if active:
            es.indices[idx]["aliases"][es.alias] = {}
        es.put_document(
            "sync-state",
            {
                "doc_kind": "sync_state",
                "status": "ready",
                "schema_version": "kifu-search-v1",
                "strict_mode": False,
                "epoch": epoch,
                "target_index": idx,
                "operation_type": None,
                "operation_ref": None,
                "diagnostics": diag,
            },
            index=idx,
        )
    deleted_s3 = sync.prune_after_sync({"active_index": "kifu-search-c"}, client=es, engine=engine)
    assert set(deleted_s3) == {"kifu-search-a", "kifu-search-b"}
    assert "kifu-search-d" in es.indices
    assert sleeps == [10.0]
