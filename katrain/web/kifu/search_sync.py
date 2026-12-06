"""Finite Elasticsearch projections after a real PostgreSQL business commit.

The existing writer's session advisory locks cover the gate, transaction,
projection and refresh. Receipts and native before/after journals remain the
recovery authority; this module adds no business journal or database table.
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from contextlib import contextmanager
from datetime import datetime, timezone
import logging
import json
import math
import os
import re
from time import perf_counter, sleep, time

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from katrain.web.core.models_db import (
    KifuAlbum,
    KifuAlbumEventSelection,
    KifuEventSelectionBatch,
    KifuNameBatch,
    KifuNameChange,
    KifuNameResearchEvidence,
    KifuPlayerName,
    KifuEventName,
    KifuRawPlayerName,
    KifuRawEventName,
)
from katrain.web.kifu.identity import strict_names_enabled
from katrain.web.kifu.name_candidates import canonical_sha256
from katrain.web.kifu.search_documents import SCHEMA_VERSION

STATE_ID = "sync-state"
logger = logging.getLogger(__name__)
_VERIFICATION_MGET_CHUNK = 500
_BLUE_GREEN_DIAGNOSTIC_KEYS = frozenset(
    {
        "source_index",
        "source_epoch",
        "source_album_count",
        "source_visible_count",
        "pg_synced_before",
        "retired_from",
        "retired_history",
        "superseded_before_ts",
        "superseded_indices",
        "activated_at",
        "verification",
        "completed_operation_type",
        "completed_operation_ref",
        "build_kind",
        "build_catalog_watermark",
    }
)


class SearchIndexPending(RuntimeError):
    """Business data may be committed; repair this original operation, never undo it."""

    def __init__(self, operation_ref, message="search_index_pending"):
        self.operation_ref = operation_ref
        super().__init__(f"{message}; repair the original operation reference")


@dataclass
class ChangeScope:
    album_ids: set[int] = field(default_factory=set)
    owners: set[tuple[str, int]] = field(default_factory=set)
    terms: set[str] = field(default_factory=set)
    changed_owners: set[tuple[str, int]] = field(default_factory=set)

    def merge(self, other):
        self.album_ids.update(other.album_ids)
        self.owners.update(other.owners)
        self.terms.update(other.terms)
        self.changed_owners.update(other.changed_owners)
        return self


@dataclass
class SyncToken:
    client: object
    state: dict
    scope: ChangeScope
    source_index: str = ""
    pg_album_count_before: int | None = None
    source_album_count: int | None = None
    source_visible_count: int | None = None
    prune_context: dict | None = None
    defer_prune: bool = False
    source_retired_history: list[str] | None = None


def sync_mode():
    mode = os.getenv("KIFU_SEARCH_SYNC_MODE", "disabled").lower()
    if mode not in {"disabled", "bootstrap", "enabled"}:
        raise ValueError("KIFU_SEARCH_SYNC_MODE must be disabled, bootstrap or enabled")
    if mode != "enabled" and os.getenv("KIFU_SEARCH_BACKEND", "legacy").lower() != "legacy":
        raise ValueError("Elasticsearch reads require enabled writer sync")
    if mode == "bootstrap" and os.getenv("KIFU_SEARCH_BOOTSTRAP_QUIESCENT") != "1":
        raise ValueError("bootstrap requires the explicit quiescent initial-build window")
    return mode


def _writer_client():
    from katrain.web.kifu.search_es import ElasticsearchClient, SearchSettings

    return ElasticsearchClient(SearchSettings.from_env(role="writer"))


def _collect_scope(value, scope):
    """Extract only explicit IDs/scopes/text from original native audit images."""
    if isinstance(value, dict):
        owner = value.get("owner")
        if isinstance(owner, dict) and owner.get("kind") in {"player", "event", "raw_player", "raw_event"}:
            if type(owner.get("id")) is int and owner["id"] > 0:
                scope.owners.add((owner["kind"], owner["id"]))
        for key, item in value.items():
            if key == "album_id" and type(item) is int and item > 0:
                scope.album_ids.add(item)
            elif key in {"affected_album_ids", "occurrence_album_ids", "album_ids"} and isinstance(item, list):
                scope.album_ids.update(x for x in item if type(x) is int and x > 0)
            elif key in {
                "player_id",
                "black_player_id",
                "white_player_id",
                "event_id",
                "raw_player_id",
                "raw_event_id",
            }:
                if type(item) is int and item > 0:
                    kind = {"black_player_id": "player", "white_player_id": "player"}.get(key, key.removesuffix("_id"))
                    scope.owners.add((kind, item))
            elif key in {"display_name", "canonical_name", "raw_value", "selected_raw", "alias"} and isinstance(
                item, str
            ):
                if item.strip():
                    scope.terms.add(item.strip().lower())
            _collect_scope(item, scope)
    elif isinstance(value, (tuple, list)):
        for item in value:
            _collect_scope(item, scope)


def _batch_scope(conn, batch_id):
    scope = ChangeScope()
    batch = conn.execute(select(KifuNameBatch.__table__).where(KifuNameBatch.id == batch_id)).mappings().one_or_none()
    if batch is None:
        raise SearchIndexPending({"batch_id": batch_id}, "original search repair journal is missing")
    artifact = batch["reviewed_artifact"]
    if not isinstance(artifact, dict):
        raise SearchIndexPending({"batch_id": batch_id}, "original search repair artifact is missing")
    _collect_scope(artifact, scope)
    receipt = artifact.get("receipt")
    guard = artifact.get("undo_guard")
    ids = {batch_id}
    if isinstance(receipt, dict):
        if (
            not isinstance(guard, dict)
            or guard.get("version") != "kifu-publication-undo-v1"
            or guard.get("receipt_sha256") != canonical_sha256(receipt)
            or guard.get("sources_sha256") != canonical_sha256(artifact.get("sources"))
        ):
            raise SearchIndexPending({"batch_id": batch_id}, "original publication receipt changed")
        ids.update(x for x in (receipt.get("reviewed_name_batch_id"), receipt.get("name_batch_id")) if x is not None)
        journals = guard.get("batches")
        if (
            not isinstance(journals, list)
            or len(journals) != len(ids)
            or {row.get("batch_id") for row in journals} != ids
        ):
            raise SearchIndexPending({"batch_id": batch_id}, "original publication journal membership changed")
        for journal in journals:
            digest = conn.scalar(select(KifuNameBatch.bundle_sha256).where(KifuNameBatch.id == journal["batch_id"]))
            columns = (
                KifuNameChange.sequence,
                KifuNameChange.target_table,
                KifuNameChange.target_row_id,
                KifuNameChange.before_image,
                KifuNameChange.after_image,
            )
            changes = [
                dict(row)
                for row in conn.execute(
                    select(*columns)
                    .where(KifuNameChange.batch_id == journal["batch_id"])
                    .order_by(KifuNameChange.sequence)
                ).mappings()
            ]
            if digest != journal.get("bundle_sha256") or canonical_sha256(changes) != journal.get("journal_sha256"):
                raise SearchIndexPending({"batch_id": batch_id}, "original publication journal changed")
        if "catalog_repairs" in artifact or "catalog_repairs_sha256" in guard:
            from katrain.kifu_ingest.catalog import _validate_catalog_repairs

            try:
                repairs = _validate_catalog_repairs(
                    conn, artifact, undone=batch["status"] == "undone", check_current=False
                )
            except (ValueError, KeyError, TypeError) as exc:
                raise SearchIndexPending({"batch_id": batch_id}, "original publication dedup child changed") from exc
            scope.album_ids.update(repairs["affected_album_ids"])
        if "rank_dispositions" in artifact or "rank_dispositions_sha256" in guard:
            from katrain.kifu_ingest.catalog import _check_rank_dispositions

            try:
                _check_rank_dispositions(
                    conn, artifact.get("logical_manifest", {}), artifact, resource=None, check_current=False
                )
            except (ValueError, TypeError, KeyError) as exc:
                raise SearchIndexPending({"batch_id": batch_id}, "original retained rank artifact changed") from exc
    else:
        original = artifact.get("bundle", artifact.get("plan"))
        if not isinstance(original, dict) or canonical_sha256(original) != batch["bundle_sha256"]:
            raise SearchIndexPending({"batch_id": batch_id}, "original name or duplicate artifact changed")
    for change in conn.execute(select(KifuNameChange.__table__).where(KifuNameChange.batch_id.in_(ids))).mappings():
        _collect_scope(change["before_image"], scope)
        _collect_scope(change["after_image"], scope)
        if change["target_table"] == KifuAlbum.__tablename__:
            scope.album_ids.add(change["target_row_id"])
        if change["target_table"] == KifuAlbumEventSelection.__tablename__:
            scope.album_ids.add(change["target_row_id"])
        for kind, table in {
            "player": "kifu_players",
            "event": "kifu_events",
            "raw_player": "kifu_raw_player_values",
            "raw_event": "kifu_raw_event_values",
        }.items():
            if change["target_table"] == table:
                scope.owners.add((kind, change["target_row_id"]))
                scope.changed_owners.add((kind, change["target_row_id"]))
        changed = ChangeScope()
        _collect_scope(change["before_image"], changed)
        _collect_scope(change["after_image"], changed)
        if change["target_table"] in {
            "kifu_player_names",
            "kifu_event_names",
            "kifu_player_aliases",
            "kifu_event_aliases",
            "kifu_name_research_evidence",
        }:
            scope.changed_owners.update(changed.owners)
    return _expand_scope(conn, scope)


def _expand_scope(conn, scope):
    """Newly public canonical owners can expose old albums through indexed FKs."""
    players = {oid for kind, oid in scope.changed_owners if kind == "player"}
    events = {oid for kind, oid in scope.changed_owners if kind == "event"}
    if scope.album_ids:
        for black, white, event in conn.execute(
            select(KifuAlbum.black_player_id, KifuAlbum.white_player_id, KifuAlbum.event_id).where(
                KifuAlbum.id.in_(scope.album_ids)
            )
        ):
            scope.owners.update(("player", value) for value in (black, white) if value is not None)
            if event is not None:
                scope.owners.add(("event", event))
    if players:
        # Keep the two indexed branches distinct; never scan the album catalog.
        scope.album_ids.update(conn.scalars(select(KifuAlbum.id).where(KifuAlbum.black_player_id.in_(players))))
        scope.album_ids.update(conn.scalars(select(KifuAlbum.id).where(KifuAlbum.white_player_id.in_(players))))
    if events:
        scope.album_ids.update(conn.scalars(select(KifuAlbum.id).where(KifuAlbum.event_id.in_(events))))
        scope.album_ids.update(
            conn.scalars(select(KifuAlbumEventSelection.album_id).where(KifuAlbumEventSelection.event_id.in_(events)))
        )
    specs = {
        "player": (KifuPlayerName, "player_id"),
        "event": (KifuEventName, "event_id"),
        "raw_player": (KifuRawPlayerName, "raw_player_id"),
        "raw_event": (KifuRawEventName, "raw_event_id"),
    }
    for kind, (model, column) in specs.items():
        owner_ids = {oid for owner_kind, oid in scope.owners if owner_kind == kind}
        if not owner_ids:
            continue
        for row in conn.execute(select(model.__table__).where(getattr(model, column).in_(owner_ids))).mappings():
            _collect_scope(dict(row), scope)
            if row["evidence_id"] is not None:
                payload = conn.scalar(
                    select(KifuNameResearchEvidence.research_payload).where(
                        KifuNameResearchEvidence.id == row["evidence_id"]
                    )
                )
                _collect_scope(payload, scope)
    return scope


def _operation_batch(conn, kind, ref):
    if kind in {"name_apply", "duplicate_apply", "catalog_publish"}:
        key = ref.get("bundle_sha256") if kind in {"name_apply", "duplicate_apply"} else ref.get("manifest_sha256")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            return None
        return (
            conn.execute(select(KifuNameBatch.__table__).where(KifuNameBatch.bundle_sha256 == key))
            .mappings()
            .one_or_none()
        )
    if kind in {"name_undo", "duplicate_undo", "catalog_undo", "sync_batch"} and type(ref.get("batch_id")) is int:
        return (
            conn.execute(select(KifuNameBatch.__table__).where(KifuNameBatch.id == ref["batch_id"]))
            .mappings()
            .one_or_none()
        )
    if kind == "event_apply" and isinstance(ref.get("bundle_sha256"), str):
        return (
            conn.execute(
                select(KifuEventSelectionBatch.__table__).where(
                    KifuEventSelectionBatch.bundle_sha256 == ref["bundle_sha256"]
                )
            )
            .mappings()
            .one_or_none()
        )
    if kind in {"event_undo", "sync_event_batch"} and type(ref.get("batch_id")) is int:
        return (
            conn.execute(select(KifuEventSelectionBatch.__table__).where(KifuEventSelectionBatch.id == ref["batch_id"]))
            .mappings()
            .one_or_none()
        )
    return None


def _operation_scope(conn, kind, ref):
    if kind == "sync_ids":
        return _expand_scope(conn, ChangeScope(album_ids=set(ref["album_ids"])))
    if kind == "manual_import":
        return _manual_scope(conn, ref)
    batch = _operation_batch(conn, kind, ref)
    if batch is None:
        return ChangeScope()
    if kind.startswith("event_") or kind == "sync_event_batch":
        from katrain.web.kifu.event_selection import _audit_images_match_review

        artifact = batch["reviewed_artifact"]
        if (
            not isinstance(artifact, dict)
            or not isinstance(artifact.get("bundle"), dict)
            or canonical_sha256(artifact["bundle"]) != batch["bundle_sha256"]
            or not _audit_images_match_review(batch)
        ):
            raise SearchIndexPending(ref, "original event-selection artifact changed")
        scope = ChangeScope()
        _collect_scope(artifact, scope)
        return _expand_scope(conn, scope)
    return _batch_scope(conn, batch["id"])


def _operation_outcome(conn, kind, ref):
    """Only a durable, recognized original journal may resolve an old pending."""
    if not isinstance(ref, dict):
        return "unknown"
    if kind == "manual_import":
        # Imports commit multiple chunks; always repair finite keys, never claim
        # the original import succeeded based on an absent native receipt.
        _read_manual_record(ref)
        return "committed"
    if (
        kind == "sync_ids"
        and isinstance(ref.get("album_ids"), list)
        and all(type(value) is int and value > 0 for value in ref["album_ids"])
    ):
        return "committed"
    batch = _operation_batch(conn, kind, ref)
    if kind in {"name_apply", "duplicate_apply", "event_apply", "catalog_publish"}:
        key = ref.get("bundle_sha256") if kind != "catalog_publish" else ref.get("manifest_sha256")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{64}", key):
            return "unknown"
        if kind == "catalog_publish" and (
            not isinstance(ref.get("publication_key"), str) or not ref["publication_key"]
        ):
            return "unknown"
        if batch is None:
            return "not_committed"
        artifact = batch.get("reviewed_artifact")
        if not isinstance(artifact, dict) or batch["status"] != "applied":
            return "unknown"
        if kind == "catalog_publish":
            return (
                "committed"
                if (
                    artifact.get("manifest_sha256") == key and artifact.get("publication_key") == ref["publication_key"]
                )
                else "unknown"
            )
        document = artifact.get("plan" if kind == "duplicate_apply" else "bundle")
        return "committed" if isinstance(document, dict) and canonical_sha256(document) == key else "unknown"
    if kind in {"name_undo", "duplicate_undo", "event_undo", "catalog_undo"}:
        if batch is None:
            return "unknown"
        return (
            "not_committed"
            if batch["status"] == "applied"
            else ("committed" if batch["status"] in {"undone", "partial_undo"} else "unknown")
        )
    if kind in {"sync_batch", "sync_event_batch"}:
        return "committed" if batch is not None else "unknown"
    return "unknown"


def _validate_state(client, state, index):
    if (
        not isinstance(state, dict)
        or state.get("status") not in {"ready", "pending"}
        or state.get("doc_kind") != "sync_state"
        or state.get("schema_version") != SCHEMA_VERSION
        or type(state.get("epoch")) is not int
        or state["epoch"] < 0
        or state.get("strict_mode") is not strict_names_enabled()
        or state.get("target_index") != index
    ):
        operation_ref = state.get("operation_ref") if isinstance(state, dict) else None
        raise SearchIndexPending(operation_ref, "search index target or state is incompatible")


def _index_alias(client):
    settings = getattr(client, "settings", None)
    alias = getattr(settings, "index_alias", None)
    return alias if isinstance(alias, str) and alias else os.getenv("KIFU_ES_INDEX_ALIAS", "kifu-search")


def _candidate_index_name(client, green_index, *, existing=None):
    alias = _index_alias(client)
    used = set(existing or ())
    used.add(green_index)
    for _ in range(16):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        candidate = f"{alias}-{stamp}-{os.urandom(3).hex()}"
        if candidate not in used:
            return candidate
    raise RuntimeError("unable to allocate unique candidate search index name")


def _creation_date_ms(entry):
    if not isinstance(entry, dict):
        return 0
    settings = entry.get("settings")
    if not isinstance(settings, dict):
        return 0
    index_cfg = settings.get("index")
    raw = index_cfg.get("creation_date") if isinstance(index_cfg, dict) else settings.get("index.creation_date")
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return 0


def _pg_album_counts(conn):
    total = conn.scalar(select(func.count()).select_from(KifuAlbum))
    visible = conn.scalar(
        select(func.count())
        .select_from(KifuAlbum)
        .where(KifuAlbum.duplicate_of_id.is_(None), KifuAlbum.list_hidden_reason.is_(None))
    )
    return int(total or 0), int(visible or 0)


def _es_album_counts(client, index):
    total = client.count_documents({"term": {"doc_kind": "album"}}, index=index)
    visible = client.count_documents(
        {"bool": {"filter": [{"term": {"doc_kind": "album"}}, {"term": {"list_visible": True}}]}},
        index=index,
    )
    return total, visible


def _is_blue_green(token):
    return bool(token.source_index) and token.source_index != token.state["target_index"]


def _ready(token):
    if token.client.resolve_index() != token.state["target_index"]:
        raise SearchIndexPending(token.state["operation_ref"], "search alias changed during publication")
    state = {**token.state, "status": "ready", "operation_type": None, "operation_ref": None}
    token.client.put_document(STATE_ID, state, index=state["target_index"], refresh=True)


def _is_numeric(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _merge_retired_history(target_index, *sources, limit=32):
    """Merge unique non-target retired index names preserving first-seen order."""
    history = []
    seen = set()
    for source in sources:
        items = source if isinstance(source, (list, tuple)) else (source,)
        for item in items:
            if isinstance(item, str) and item and item != target_index and item not in seen:
                seen.add(item)
                history.append(item)
                if limit is not None and len(history) >= limit:
                    return history
    return history


def _read_sync_state(client, index):
    doc = client.get_document(STATE_ID, index=index)
    return doc.get("_source") if doc.get("found") is True else None


def _ready_blue(token, verification):
    blue = token.state["target_index"]
    green = token.source_index
    if token.client.resolve_index() != green:
        raise SearchIndexPending(token.state["operation_ref"], "search alias changed during publication")
    diag = deepcopy(token.state.get("diagnostics")) if isinstance(token.state.get("diagnostics"), dict) else {}
    diag.pop("activated_at", None)
    prev_history = token.source_retired_history
    if prev_history is None:
        green_state = _read_sync_state(token.client, green) or {}
        green_diag = green_state.get("diagnostics") if isinstance(green_state.get("diagnostics"), dict) else {}
        retired_history = _merge_retired_history(
            blue,
            [green],
            green_diag.get("retired_from"),
            green_diag.get("retired_history"),
        )
    else:
        retired_history = _merge_retired_history(blue, [green], prev_history)
    diag.update(
        {
            "retired_from": green,
            "retired_history": retired_history,
            "completed_operation_type": token.state["operation_type"],
            "completed_operation_ref": deepcopy(token.state["operation_ref"]),
            "verification": verification,
        }
    )
    ready_state = {
        **token.state,
        "status": "ready",
        "operation_type": None,
        "operation_ref": None,
        "diagnostics": diag,
    }
    token.client.put_document(STATE_ID, ready_state, index=blue, refresh=True)
    checked_source = _read_sync_state(token.client, blue)
    _validate_state(token.client, checked_source, blue)
    if checked_source.get("status") != "ready" or checked_source.get("epoch") != ready_state["epoch"]:
        raise SearchIndexPending(token.state["operation_ref"], "blue sync-state readiness check failed")
    return ready_state


def _activate_and_confirm(client, index, *, previous=None):
    """Atomically switch the search alias to index, verifying ambiguous transient errors."""
    from katrain.web.kifu.search_es import SearchUnavailable

    try:
        return client.activate(index, previous=previous)
    except SearchUnavailable as exc:
        try:
            aliases = client.resolve_aliases()
        except SearchUnavailable:
            raise exc
        if aliases == [index]:
            return {"acknowledged": True, "confirmed_via_resolve_aliases": True}
        raise exc


def _stamp_activated_at(client, index, state, activated_at):
    try:
        diag = deepcopy(state.get("diagnostics")) if isinstance(state.get("diagnostics"), dict) else {}
        diag["activated_at"] = activated_at
        updated = {**state, "diagnostics": diag}
        client.put_document(STATE_ID, updated, index=index, refresh=True)
        return updated
    except Exception as exc:
        logger.warning("Failed to stamp activated_at on %s: %s", index, exc)
        return state


def _verify_blue_index(conn, client, token, actions):
    """Verify blue candidate documents and album/visibility counts before alias swap."""
    blue = token.state["target_index"]
    green = token.source_index
    ref = token.state.get("operation_ref")
    if client.resolve_index() != green:
        raise SearchIndexPending(ref, "search alias changed during blue verification")
    blue_doc = client.get_document(STATE_ID, index=blue)
    blue_state = blue_doc.get("_source") if blue_doc.get("found") is True else None
    _validate_state(client, blue_state, blue)
    if (
        blue_doc.get("_index", blue) != blue
        or blue_state.get("status") != "pending"
        or blue_state.get("epoch") != token.state["epoch"]
        or blue_state.get("schema_version") != SCHEMA_VERSION
        or blue_state.get("strict_mode") is not strict_names_enabled()
    ):
        raise SearchIndexPending(ref, "blue sync-state is invalid for verification")

    final_ops = {}
    for action in actions:
        final_ops[action["_id"]] = action
    ordered_ops = list(final_ops.values())
    for start in range(0, len(ordered_ops), _VERIFICATION_MGET_CHUNK):
        chunk = ordered_ops[start : start + _VERIFICATION_MGET_CHUNK]
        resp = client.mget([op["_id"] for op in chunk], index=blue)
        docs = resp.get("docs")
        if not isinstance(docs, list) or len(docs) != len(chunk):
            raise SearchIndexPending(ref, "incomplete blue verification mget")
        for op, got in zip(chunk, docs):
            op_type = op.get("_op_type", "index")
            if op_type == "index":
                if (
                    not isinstance(got, dict)
                    or got.get("found") is not True
                    or got.get("_index") != blue
                    or got.get("_source") != op.get("_source")
                ):
                    raise SearchIndexPending(ref, f"blue document mismatch for {op['_id']}")
            elif op_type == "delete":
                if not isinstance(got, dict) or got.get("found") is not False:
                    raise SearchIndexPending(ref, f"blue deleted document still present for {op['_id']}")
            else:
                raise SearchIndexPending(ref, f"unsupported action type {op_type}")

    blue_albums, blue_visible = _es_album_counts(client, blue)
    diag = blue_state.get("diagnostics") if isinstance(blue_state.get("diagnostics"), dict) else {}
    pg_synced_before = diag.get("pg_synced_before")
    if pg_synced_before is True:
        pg_total, pg_visible = _pg_album_counts(conn)
        if blue_albums != pg_total or blue_visible != pg_visible:
            raise SearchIndexPending(ref, "blue album counts diverge from PostgreSQL")
    else:
        source_album_count = diag.get("source_album_count", token.source_album_count)
        source_visible_count = diag.get("source_visible_count", token.source_visible_count)
        if type(source_album_count) is not int or type(source_visible_count) is not int:
            raise SearchIndexPending(ref, "blue verification missing source baseline counts")
        album_ops = {doc_id: op for doc_id, op in final_ops.items() if doc_id.startswith("album:")}
        old_affected_albums = 0
        old_affected_visible = 0
        new_affected_albums = 0
        new_affected_visible = 0
        if album_ops:
            album_ids = list(album_ops.keys())
            for start in range(0, len(album_ids), _VERIFICATION_MGET_CHUNK):
                id_chunk = album_ids[start : start + _VERIFICATION_MGET_CHUNK]
                resp = client.mget(id_chunk, index=green)
                docs = resp.get("docs")
                if not isinstance(docs, list) or len(docs) != len(id_chunk):
                    raise SearchIndexPending(ref, "incomplete green baseline mget")
                for got in docs:
                    if isinstance(got, dict) and got.get("found") is True:
                        src = got.get("_source") or {}
                        if src.get("doc_kind") == "album":
                            old_affected_albums += 1
                            if src.get("list_visible") is True:
                                old_affected_visible += 1
            for op in album_ops.values():
                if op.get("_op_type", "index") == "index":
                    src = op.get("_source") or {}
                    if src.get("doc_kind") == "album":
                        new_affected_albums += 1
                        if src.get("list_visible") is True:
                            new_affected_visible += 1
        expected_albums = source_album_count - old_affected_albums + new_affected_albums
        expected_visible = source_visible_count - old_affected_visible + new_affected_visible
        if blue_albums != expected_albums or blue_visible != expected_visible:
            raise SearchIndexPending(ref, "blue album counts diverge from drift-adjusted baseline")

    verification = {
        "album_count": blue_albums,
        "visible_count": blue_visible,
        "verified_action_ids": len(final_ops),
    }
    if conn is not None and hasattr(conn, "scalars"):
        duplicate_ids = sorted(conn.scalars(select(KifuAlbum.id).where(KifuAlbum.duplicate_of_id.is_not(None))))
        verification["duplicate_ids_sha256"] = canonical_sha256(duplicate_ids)
    return verification


@contextmanager
def _stage_timing(token, stage, counts, *, started=None):
    started = perf_counter() if started is None else started
    outcome = "error"
    try:
        yield
        outcome = "ok"
    finally:
        fields = {
            "stage": stage,
            "operation_ref_sha256": canonical_sha256(token.state["operation_ref"]),
            "action_count": counts["action_count"],
            "bulk_batch": counts.get("bulk_batch", 0),
            "elapsed_ms": round((perf_counter() - started) * 1000, 3),
            "outcome": outcome,
        }
        logger.info("kifu_search_sync_stage %s", json.dumps(fields, sort_keys=True), extra=fields)


def _apply_projection(conn, token):
    counts = {"action_count": 0}
    blue_green = _is_blue_green(token)
    target_index = token.state["target_index"]
    with _stage_timing(token, "projection", counts):
        scope = token.scope.merge(_operation_scope(conn, token.state["operation_type"], token.state["operation_ref"]))
        actions = _project_actions(conn, scope)
        counts["action_count"] = len(actions)
    if actions:
        from katrain.web.kifu.search_es import iter_bulk_batches

        started = perf_counter()
        for number, batch in enumerate(iter_bulk_batches(actions), 1):
            with _stage_timing(token, "bulk", {"action_count": len(batch), "bulk_batch": number}, started=started):
                response = token.client.bulk(batch, index=target_index, retry_transient=True)
                if response.get("errors") or any(
                    next(iter(item.values())).get("error") for item in response.get("items", [])
                ):
                    raise RuntimeError("Elasticsearch bulk contains failed items")
            started = perf_counter()
    ready_state = None
    with _stage_timing(token, "refresh_ready", counts):
        if blue_green:
            token.client.update_settings({"refresh_interval": "1s"}, index=target_index)
            token.client.refresh(index=target_index)
            verification = _verify_blue_index(conn, token.client, token, actions)
            ready_state = _ready_blue(token, verification)
        else:
            token.client.refresh(index=target_index)
            _ready(token)
    if not blue_green:
        return scope, None
    _activate_and_confirm(token.client, target_index, previous=token.source_index)
    activated_at = time()
    return scope, {
        "active_index": target_index,
        "just_retired": token.source_index,
        "activated_at": activated_at,
        "ready_state": ready_state,
    }


def _is_valid_superseded_manual_record(path, record):
    if not isinstance(record, dict) or record.get("version") != 1:
        return False
    status = record.get("status")
    if status == "repaired":
        return (
            isinstance(record.get("input_sha256"), str)
            and bool(record["input_sha256"])
            and isinstance(record.get("record_sha256"), str)
            and bool(record["record_sha256"])
            and ("run_id" not in record or (isinstance(record["run_id"], str) and bool(record["run_id"])))
            and type(record.get("source_count")) is int
            and record["source_count"] > 0
            and type(record.get("affected_album_count")) is int
            and record["affected_album_count"] >= 0
        )
    if status == "pending":
        if not isinstance(record.get("input_sha256"), str) or not isinstance(record.get("record_sha256"), str):
            return False
        try:
            _read_manual_record(
                {
                    "record_path": str(path),
                    "input_sha256": record["input_sha256"],
                    "record_sha256": record["record_sha256"],
                }
            )
            return True
        except ValueError:
            return False
    return False


def _finalize_manual_if_pending(conn, ref, *, scope=None, allow_superseded=False):
    from pathlib import Path

    if not isinstance(ref, dict) or not isinstance(ref.get("record_path"), str):
        return False
    path = Path(ref["record_path"])
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("manual import recovery record path is unsafe")
    try:
        record = _load_manual_record_file(path)
    except FileNotFoundError:
        return False
    if not isinstance(record, dict):
        raise ValueError("manual import original recovery record changed")
    same_identity = record.get("input_sha256") == ref.get("input_sha256") and record.get("record_sha256") == ref.get(
        "record_sha256"
    )
    if not same_identity:
        if allow_superseded and _is_valid_superseded_manual_record(path, record):
            return False
        raise ValueError("manual import original recovery record changed")
    if record.get("status") == "repaired":
        return False
    if record.get("status") != "pending":
        raise ValueError("manual import original recovery record changed")
    effective_scope = _manual_scope(conn, ref) if scope is None else scope
    _summarize_manual(ref, effective_scope)
    return True


def _inspect_candidate_state(client, idx):
    from katrain.web.kifu.search_es import SearchUnavailable

    try:
        doc = client.get_document(STATE_ID, index=idx)
    except SearchUnavailable as exc:
        if exc.status_code == 404:
            return {"delete": True, "state": None}
        if exc.status_code == 503:
            raise SearchIndexPending(None, f"candidate {idx} is unreadable or recovering") from exc
        raise
    if doc.get("found") is False:
        return {"delete": True, "state": None}
    return {"delete": False, "state": doc.get("_source")}


def _verify_preswap_ready_candidate(conn, client, idx, state, diag):
    _validate_state(client, state, idx)
    verification = diag.get("verification")
    if (
        not isinstance(verification, dict)
        or type(verification.get("album_count")) is not int
        or type(verification.get("visible_count")) is not int
    ):
        raise SearchIndexPending(diag.get("completed_operation_ref"), "pre-swap candidate lacks verification metadata")
    live_albums, live_visible = _es_album_counts(client, idx)
    if live_albums != verification["album_count"] or live_visible != verification["visible_count"]:
        raise SearchIndexPending(
            diag.get("completed_operation_ref"), "pre-swap candidate live counts mismatch verification"
        )
    if diag.get("pg_synced_before") is True:
        pg_total, pg_visible = _pg_album_counts(conn)
        if live_albums != pg_total or live_visible != pg_visible:
            raise SearchIndexPending(diag.get("completed_operation_ref"), "pre-swap candidate diverges from PostgreSQL")


def _reconcile_unaliased_candidates(conn, client, green, green_state):
    """Single-pass inspection and lineage-checked reconciliation of unaliased indices."""
    all_indices = client.list_indices()
    green_creation_ms = _creation_date_ms(all_indices.get(green))
    snapshots = [
        (_creation_date_ms(entry), idx, _inspect_candidate_state(client, idx))
        for idx, entry in all_indices.items()
        if idx != green and not entry.get("aliases")
    ]

    immediate_deletes = []
    remaining = []
    for creation_ms, idx, info in snapshots:
        state = info["state"]
        if (
            info["delete"]
            or not isinstance(state, dict)
            or state.get("doc_kind") != "sync_state"
            or state.get("target_index") != idx
            or state.get("status") == "building"
        ):
            immediate_deletes.append(idx)
        else:
            epoch_val = state.get("epoch")
            remaining.append((creation_ms, epoch_val if type(epoch_val) is int else -1, idx, state))

    for idx in immediate_deletes:
        client.delete_index(idx)

    remaining.sort()
    by_idx = {idx: st for _, _, idx, st in remaining}
    retired_chain = set()
    initial_green_diag = green_state.get("diagnostics") if isinstance(green_state.get("diagnostics"), dict) else {}
    queue = deque()

    def _enqueue_retired(raw_value):
        if isinstance(raw_value, str) and raw_value and raw_value != green and raw_value not in retired_chain:
            queue.append(raw_value)
        elif isinstance(raw_value, (list, tuple)):
            for item in raw_value:
                if isinstance(item, str) and item and item != green and item not in retired_chain:
                    queue.append(item)

    _enqueue_retired(initial_green_diag.get("retired_from"))
    _enqueue_retired(initial_green_diag.get("retired_history"))
    while queue:
        cursor = queue.popleft()
        if cursor in retired_chain or cursor == green:
            continue
        retired_chain.add(cursor)
        prev_state = by_idx.get(cursor)
        prev_diag = (
            prev_state.get("diagnostics")
            if isinstance(prev_state, dict) and isinstance(prev_state.get("diagnostics"), dict)
            else {}
        )
        _enqueue_retired(prev_diag.get("retired_from"))
        _enqueue_retired(prev_diag.get("retired_history"))
    last_swap = None
    manual_jobs = []
    for creation_ms, _epoch, idx, state in remaining:
        diag = state.get("diagnostics") if isinstance(state.get("diagnostics"), dict) else {}
        if diag.get("build_kind") == "cli_build":
            continue

        green_diag = green_state.get("diagnostics") if isinstance(green_state.get("diagnostics"), dict) else {}
        is_cli_replacement = green_diag.get("build_kind") == "cli_build" and (
            "retired_from" in green_diag or "superseded_before_ts" in green_diag or "superseded_indices" in green_diag
        )
        superseded_set = {
            name for name in (green_diag.get("superseded_indices") or ()) if isinstance(name, str) and name
        }
        raw_superseded_ts = green_diag.get("superseded_before_ts")
        superseded_cutoff_ms = (
            max(green_creation_ms, int(raw_superseded_ts * 1000))
            if _is_numeric(raw_superseded_ts)
            else green_creation_ms
        )

        status = state.get("status")
        if status == "pending":
            _validate_state(client, state, idx)
            outcome = _operation_outcome(conn, state.get("operation_type"), state.get("operation_ref"))
            if outcome == "not_committed":
                client.delete_index(idx)
                continue
            if outcome == "unknown":
                raise SearchIndexPending(state.get("operation_ref"), "unresolved earlier search publication")
            if outcome != "committed":
                raise SearchIndexPending(state.get("operation_ref"), "unrecognized operation outcome")
            if (
                diag.get("source_index") != green
                or diag.get("source_epoch") != green_state["epoch"]
                or state["epoch"] <= green_state["epoch"]
            ):
                if (
                    is_cli_replacement
                    and idx not in retired_chain
                    and (idx in superseded_set or creation_ms <= superseded_cutoff_ms)
                ):
                    client.delete_index(idx)
                    continue
                raise SearchIndexPending(
                    state.get("operation_ref"), "pending candidate lineage diverges from active index"
                )
            recovery_token = SyncToken(
                client=client,
                state=state,
                scope=ChangeScope(),
                source_index=green,
                source_album_count=diag.get("source_album_count"),
                source_visible_count=diag.get("source_visible_count"),
                source_retired_history=_merge_retired_history(
                    idx,
                    [green],
                    green_diag.get("retired_from"),
                    green_diag.get("retired_history"),
                ),
            )
            scope, swap_result = _apply_projection(conn, recovery_token)
            if swap_result is None:
                continue
            ready_state = swap_result["ready_state"]
            activated_at = swap_result["activated_at"]
            manual_op = (state.get("operation_ref"), scope) if state.get("operation_type") == "manual_import" else None
        elif status == "ready":
            is_preswap_successor = (
                diag.get("source_index") == green
                and diag.get("source_epoch") == green_state["epoch"]
                and type(state.get("epoch")) is int
                and state["epoch"] > green_state["epoch"]
            )
            if not is_preswap_successor:
                if idx == green_diag.get("retired_from") or idx in retired_chain:
                    continue
                if (
                    is_cli_replacement
                    and diag.get("build_kind") != "cli_build"
                    and "activated_at" not in diag
                    and (idx in superseded_set or creation_ms <= superseded_cutoff_ms)
                ):
                    client.delete_index(idx)
                    continue
                if (
                    creation_ms < green_creation_ms
                    or (
                        "activated_at" in diag
                        and type(state.get("epoch")) is int
                        and state["epoch"] < green_state["epoch"]
                    )
                    or (
                        creation_ms == green_creation_ms
                        and type(state.get("epoch")) is int
                        and state["epoch"] < green_state["epoch"]
                    )
                ):
                    continue
                raise SearchIndexPending(
                    diag.get("completed_operation_ref") or state.get("operation_ref"),
                    f"unrecognized unaliased ready candidate {idx}",
                )
            _verify_preswap_ready_candidate(conn, client, idx, state, diag)
            _activate_and_confirm(client, idx, previous=green)
            activated_at = time()
            ready_state = state
            manual_op = (
                (diag.get("completed_operation_ref"), None)
                if diag.get("completed_operation_type") == "manual_import"
                else None
            )
        else:
            raise SearchIndexPending(state.get("operation_ref"), f"unexpected candidate status {status!r}")

        updated_state = _stamp_activated_at(client, idx, ready_state, activated_at)
        if manual_op is not None:
            manual_jobs.append(manual_op)
        last_swap = {
            "active_index": idx,
            "just_retired": green,
            "just_retired_at": activated_at,
        }
        green = idx
        green_state = updated_state
        green_creation_ms = creation_ms

    return green, green_state, last_swap, manual_jobs


def _manual_job_key(ref):
    return (ref.get("record_path"), ref.get("record_sha256")) if isinstance(ref, dict) else None


def _recover_active_and_candidates(conn, client, *, unresolved_msg):
    green = client.resolve_index()
    green_state = _read_sync_state(client, green)
    _validate_state(client, green_state, green)
    client.ensure_writable(green)
    manual_jobs = []
    seen_manual_keys = set()

    def _add_manual_job(ref, scope, allow_superseded):
        key = _manual_job_key(ref)
        if key is not None:
            if key in seen_manual_keys:
                return
            seen_manual_keys.add(key)
        manual_jobs.append((ref, scope, allow_superseded))

    if green_state["status"] == "pending":
        outcome = _operation_outcome(conn, green_state.get("operation_type"), green_state.get("operation_ref"))
        old = SyncToken(client, green_state, ChangeScope(), source_index="")
        if outcome == "committed":
            scope_old, _ = _apply_projection(conn, old)
            if green_state.get("operation_type") == "manual_import":
                _add_manual_job(green_state.get("operation_ref"), scope_old, False)
        elif outcome == "not_committed":
            _ready(old)
        else:
            raise SearchIndexPending(green_state.get("operation_ref"), unresolved_msg)
        green_state = _read_sync_state(client, green)
        _validate_state(client, green_state, green)
    green, green_state, last_swap, extra_manuals = _reconcile_unaliased_candidates(conn, client, green, green_state)
    for manual_ref, manual_scope in extra_manuals:
        _add_manual_job(manual_ref, manual_scope, False)
    diag = green_state.get("diagnostics") if isinstance(green_state.get("diagnostics"), dict) else {}
    if diag.get("completed_operation_type") == "manual_import":
        _add_manual_job(diag.get("completed_operation_ref"), None, True)
    return green, green_state, last_swap, manual_jobs


def _cleanup_failed_blue(client, blue_index, green_index):
    if green_index:
        try:
            client.ensure_writable(green_index)
        except Exception as exc:
            logger.warning("Failed to verify active index %s writable after error: %s", green_index, exc)
    if blue_index:
        try:
            client.delete_index(blue_index)
        except Exception as exc:
            logger.warning("Failed to clean up aborted candidate index %s: %s", blue_index, exc)


def _parse_retain_previous():
    val = int(os.getenv("KIFU_ES_RETAIN_PREVIOUS_INDICES", "1").strip())
    if val < 0:
        raise ValueError("KIFU_ES_RETAIN_PREVIOUS_INDICES must be >= 0")
    return val


def _parse_drain_seconds():
    val = float(os.getenv("KIFU_ES_INDEX_DRAIN_SECONDS", "10.0").strip())
    if not math.isfinite(val) or val < 0.0:
        raise ValueError("KIFU_ES_INDEX_DRAIN_SECONDS must be finite and >= 0")
    return val


def _collect_retired_indices(
    es,
    all_indices,
    active_index,
    active_aliases,
    active_creation_ms,
    active_state=None,
    *,
    just_retired=None,
    just_retired_at=None,
    fallback_now=None,
):
    active_state_dict = active_state if isinstance(active_state, dict) else {}
    active_epoch = active_state_dict.get("epoch") if type(active_state_dict.get("epoch")) is int else -1
    active_diag = active_state_dict.get("diagnostics") if isinstance(active_state_dict.get("diagnostics"), dict) else {}
    raw_active_history = active_diag.get("retired_history")
    active_retired_history = (
        {item for item in raw_active_history if isinstance(item, str) and item}
        if isinstance(raw_active_history, (list, tuple))
        else set()
    )
    raw_items = {}
    for idx, entry in all_indices.items():
        if idx == active_index or idx in active_aliases or entry.get("aliases"):
            continue
        try:
            state = _read_sync_state(es, idx)
        except Exception as exc:
            if getattr(exc, "status_code", None) in {404, 503}:
                continue
            raise
        if (
            not isinstance(state, dict)
            or state.get("doc_kind") != "sync_state"
            or state.get("target_index") != idx
            or state.get("status") != "ready"
        ):
            continue
        diag = state.get("diagnostics") if isinstance(state.get("diagnostics"), dict) else {}
        creation_ms = _creation_date_ms(entry)
        in_active_retired = idx == active_diag.get("retired_from") or idx in active_retired_history
        if (
            diag.get("build_kind") == "cli_build"
            and creation_ms > active_creation_ms
            and "activated_at" not in diag
            and not in_active_retired
        ):
            continue
        activated_at = diag.get("activated_at")
        epoch = state.get("epoch") if type(state.get("epoch")) is int else -1
        if not ("activated_at" in diag or epoch <= active_epoch or in_active_retired):
            continue
        raw_items[idx] = {
            "index": idx,
            "creation_ms": creation_ms,
            "epoch": epoch,
            "activated_at": activated_at,
            "diagnostics": diag,
            "effective_activated_sec": float(activated_at) if _is_numeric(activated_at) else creation_ms / 1000.0,
        }

    chain_depth = {}
    visited = {active_index}
    visited_diags = [active_diag]
    depth = 1
    while True:
        next_idx = None
        for source_diag in reversed(visited_diags):
            direct = source_diag.get("retired_from")
            if (
                source_diag is visited_diags[-1]
                and isinstance(direct, str)
                and direct in raw_items
                and direct not in visited
            ):
                next_idx = direct
                break
            hist = source_diag.get("retired_history")
            if isinstance(hist, (list, tuple)):
                for cand in hist:
                    if isinstance(cand, str) and cand in raw_items and cand not in visited:
                        next_idx = cand
                        break
            if next_idx is not None:
                break
        if next_idx is None:
            break
        visited.add(next_idx)
        chain_depth[next_idx] = depth
        visited_diags.append(raw_items[next_idx]["diagnostics"])
        depth += 1

    retired_by = {}
    retired_by_rank = {}
    active_succ = {
        "index": active_index,
        "epoch": active_epoch,
        "creation_ms": active_creation_ms,
        "activated_at": active_diag.get("activated_at"),
        "diagnostics": active_diag,
    }
    for succ in (active_succ, *raw_items.values()):
        if (
            succ["index"] != active_index
            and succ["index"] not in chain_depth
            and "activated_at" not in succ["diagnostics"]
        ):
            continue
        target = succ["diagnostics"].get("retired_from")
        if not isinstance(target, str) or not target or target not in raw_items or target == succ["index"]:
            continue
        target_item = raw_items[target]
        if succ["index"] != active_index:
            if (
                _is_numeric(succ.get("activated_at"))
                and _is_numeric(target_item.get("activated_at"))
                and float(succ["activated_at"]) < float(target_item["activated_at"])
            ) or (target in chain_depth and succ["epoch"] <= target_item["epoch"]):
                continue
        succ_act = float(succ["activated_at"]) if _is_numeric(succ["activated_at"]) else float("-inf")
        rank = (1 if succ["index"] == active_index else 0, succ["epoch"], succ["creation_ms"], succ_act)
        if target not in retired_by_rank or rank > retired_by_rank[target]:
            retired_by_rank[target] = rank
            retired_by[target] = succ

    default_now = time() if fallback_now is None else fallback_now
    retired = []
    for idx, item in raw_items.items():
        if idx == just_retired and _is_numeric(just_retired_at):
            retired_sec = float(just_retired_at)
            drain_retired_at = retired_sec
        elif idx in retired_by:
            succ = retired_by[idx]
            if _is_numeric(succ.get("activated_at")):
                retired_sec = float(succ["activated_at"])
                drain_retired_at = retired_sec
            elif succ["index"] == active_index:
                retired_sec = default_now
                drain_retired_at = default_now
            elif _is_numeric(item["activated_at"]):
                retired_sec = float(item["activated_at"])
                drain_retired_at = default_now
            else:
                retired_sec = default_now
                drain_retired_at = default_now
        elif _is_numeric(item["activated_at"]):
            retired_sec = float(item["activated_at"])
            drain_retired_at = default_now if idx in chain_depth else retired_sec
        else:
            retired_sec = item["creation_ms"] / 1000.0
            drain_retired_at = default_now

        retired.append(
            {
                "index": idx,
                "chain_depth": chain_depth.get(idx, 10**9),
                "retired_sec": retired_sec,
                "drain_retired_at": drain_retired_at,
                "effective_activated_sec": item["effective_activated_sec"],
                "creation_ms": item["creation_ms"],
                "epoch": item["epoch"],
                "activated_at": item["activated_at"],
            }
        )
    retired.sort(
        key=lambda item: (
            -item["chain_depth"],
            item["retired_sec"],
            item["effective_activated_sec"],
            item["creation_ms"],
            item["epoch"],
            item["index"],
        ),
        reverse=True,
    )
    return retired


def _compute_delete_targets(
    es,
    all_indices,
    active_index,
    active_aliases,
    active_state,
    retain_previous,
    just_retired,
    just_retired_at,
    *,
    fallback_now=None,
):
    if not active_index or active_index not in active_aliases or len(active_aliases) != 1:
        return []
    active_entry = all_indices.get(active_index)
    if not isinstance(active_entry, dict):
        return []
    active_creation_ms = _creation_date_ms(active_entry)
    active_state_dict = active_state if isinstance(active_state, dict) else {}
    default_now = time() if fallback_now is None else fallback_now

    retired = _collect_retired_indices(
        es,
        all_indices,
        active_index,
        active_aliases,
        active_creation_ms,
        active_state=active_state_dict,
        just_retired=just_retired,
        just_retired_at=just_retired_at,
        fallback_now=default_now,
    )
    return [(candidate["index"], candidate["drain_retired_at"]) for candidate in retired[retain_previous:]]


def prune_after_sync(prune_context, *, client=None, engine=None) -> list[str]:
    """Drain and delete unaliased retired indices beyond KIFU_ES_RETAIN_PREVIOUS_INDICES."""
    deleted = []
    local_client = None
    try:
        retain_previous = _parse_retain_previous()
        drain_seconds = _parse_drain_seconds()
        ctx = prune_context if isinstance(prune_context, dict) else {}
        if client is None:
            local_client = _writer_client()
            es = local_client
        else:
            es = client

        active_aliases = es.resolve_aliases()
        active_index = ctx.get("active_index")
        if not active_index:
            if len(active_aliases) != 1:
                return deleted
            active_index = active_aliases[0]
        if active_index not in active_aliases or len(active_aliases) != 1:
            return deleted

        all_indices = es.list_indices()
        if not isinstance(all_indices.get(active_index), dict):
            return deleted
        active_state = _read_sync_state(es, active_index) or {}
        active_diag = active_state.get("diagnostics") if isinstance(active_state.get("diagnostics"), dict) else {}
        active_activated_at = active_diag.get("activated_at")
        just_retired = ctx.get("just_retired")
        just_retired_at = ctx.get("just_retired_at")

        plan_now = time()
        delete_targets = _compute_delete_targets(
            es,
            all_indices,
            active_index,
            active_aliases,
            active_state,
            retain_previous,
            just_retired,
            just_retired_at,
            fallback_now=plan_now,
        )

        for idx, retired_at in reversed(delete_targets):
            try:
                planned_state = _read_sync_state(es, idx) or {}
            except Exception:
                continue
            planned_diag = (
                planned_state.get("diagnostics") if isinstance(planned_state.get("diagnostics"), dict) else {}
            )
            planned_cand_activated_at = planned_diag.get("activated_at")
            planned_cand_creation_ms = _creation_date_ms(all_indices.get(idx))

            remaining = max(0.0, drain_seconds - (time() - retired_at))
            if remaining > 0.0:
                sleep(remaining)
            try:

                def _delete_if_unaliased():
                    current_aliases = es.resolve_aliases()
                    if len(current_aliases) != 1:
                        return False
                    current_active = current_aliases[0]
                    current_indices = es.list_indices()
                    if (
                        idx not in current_indices
                        or idx == current_active
                        or idx in current_aliases
                        or current_indices[idx].get("aliases")
                    ):
                        return False
                    current_active_state = _read_sync_state(es, current_active) or {}
                    current_active_diag = (
                        current_active_state.get("diagnostics")
                        if isinstance(current_active_state.get("diagnostics"), dict)
                        else {}
                    )
                    current_idx_state = _read_sync_state(es, idx) or {}
                    current_idx_diag = (
                        current_idx_state.get("diagnostics")
                        if isinstance(current_idx_state.get("diagnostics"), dict)
                        else {}
                    )
                    now_locked = time()
                    same_generation = (
                        current_active == active_index
                        and current_active_state.get("epoch") == active_state.get("epoch")
                        and current_active_diag.get("activated_at") == active_activated_at
                        and current_idx_state.get("epoch") == planned_state.get("epoch")
                        and current_idx_diag.get("activated_at") == planned_cand_activated_at
                        and _creation_date_ms(current_indices.get(idx)) == planned_cand_creation_ms
                    )
                    fresh_targets = dict(
                        _compute_delete_targets(
                            es,
                            current_indices,
                            current_active,
                            current_aliases,
                            current_active_state,
                            retain_previous,
                            just_retired if same_generation else None,
                            just_retired_at if same_generation else None,
                            fallback_now=plan_now if same_generation else now_locked,
                        )
                    )
                    if idx not in fresh_targets:
                        return False
                    fresh_retired_at = fresh_targets[idx]
                    if (now_locked - fresh_retired_at) < drain_seconds:
                        return False
                    es.delete_index(idx)
                    return True

                if engine is not None:
                    from katrain.web.kifu.name_batch import _locked_write

                    with _locked_write(engine, lock_timeout_ms=2000, _search_maintenance=True):
                        if _delete_if_unaliased():
                            deleted.append(idx)
                else:
                    if _delete_if_unaliased():
                        deleted.append(idx)
            except Exception as exc:
                logger.warning("Failed to prune retired search index %s: %s", idx, exc)
    except Exception as exc:
        logger.warning("Post-sync search index pruning failed: %s", exc)
    finally:
        if local_client is not None:
            try:
                local_client.close()
            except Exception as exc:
                logger.warning("Failed to close temporary prune search client: %s", exc)
    return deleted


def begin_sync(conn, operation_type, operation_ref):
    mode = sync_mode()
    if mode == "bootstrap":
        bootstrap_client = _writer_client()
        try:
            if bootstrap_client.alias_exists():
                raise ValueError("bootstrap bypass requires no active search alias")
        finally:
            bootstrap_client.close()
    if mode != "enabled":
        return None
    client = _writer_client()
    created_blue = None
    clone_attempted = False
    green = None
    try:
        try:
            green, green_state, _, manual_jobs = _recover_active_and_candidates(
                conn, client, unresolved_msg="unresolved earlier search publication"
            )
        except SearchIndexPending:
            raise
        except Exception as exc:
            raise SearchIndexPending(operation_ref, "search gate could not be established") from exc

        for manual_ref, manual_scope, allow_superseded in manual_jobs:
            _finalize_manual_if_pending(conn, manual_ref, scope=manual_scope, allow_superseded=allow_superseded)

        try:
            scope = _operation_scope(conn, operation_type, operation_ref)
            green_album_count, green_visible_count = _es_album_counts(client, green)
            pg_total, pg_visible = _pg_album_counts(conn)
            pg_synced_before = green_album_count == pg_total and green_visible_count == pg_visible
            existing = set(client.list_indices())
            blue_index = _candidate_index_name(client, green, existing=existing)
            clone_attempted = True
            try:
                client.clone_index(green, blue_index)
                created_blue = blue_index
            except Exception as clone_exc:
                if getattr(clone_exc, "created_index", None) == blue_index:
                    created_blue = blue_index
                raise
            inherited = green_state.get("diagnostics") if isinstance(green_state.get("diagnostics"), dict) else {}
            blue_diagnostics = {
                key: deepcopy(value) for key, value in inherited.items() if key not in _BLUE_GREEN_DIAGNOSTIC_KEYS
            }
            blue_diagnostics.update(
                {
                    "source_index": green,
                    "source_epoch": green_state["epoch"],
                    "source_album_count": green_album_count,
                    "source_visible_count": green_visible_count,
                    "pg_synced_before": pg_synced_before,
                }
            )
            pending = {
                **green_state,
                "doc_kind": "sync_state",
                "schema_version": SCHEMA_VERSION,
                "strict_mode": strict_names_enabled(),
                "status": "pending",
                "epoch": green_state["epoch"] + 1,
                "operation_type": operation_type,
                "operation_ref": operation_ref,
                "target_index": blue_index,
                "diagnostics": blue_diagnostics,
            }
            client.put_document(STATE_ID, pending, index=blue_index, refresh=True)
            return SyncToken(
                client=client,
                state=pending,
                scope=scope,
                source_index=green,
                pg_album_count_before=pg_total,
                source_album_count=green_album_count,
                source_visible_count=green_visible_count,
                source_retired_history=_merge_retired_history(
                    blue_index,
                    [green],
                    inherited.get("retired_from"),
                    inherited.get("retired_history"),
                ),
            )
        except SearchIndexPending:
            raise
        except Exception as exc:
            raise SearchIndexPending(operation_ref, "search gate could not be established") from exc
    except BaseException:
        if clone_attempted:
            _cleanup_failed_blue(client, created_blue, green)
        client.close()
        raise


def finish_sync(conn, token):
    if token is None:
        return
    try:
        try:
            scope, swap_result = _apply_projection(conn, token)
        except Exception as exc:
            if isinstance(exc, SearchIndexPending):
                raise
            raise SearchIndexPending(token.state["operation_ref"]) from exc
        prune_context = None
        if swap_result is not None:
            _stamp_activated_at(
                token.client,
                swap_result["active_index"],
                swap_result["ready_state"],
                swap_result["activated_at"],
            )
            prune_context = {
                "active_index": swap_result["active_index"],
                "just_retired": swap_result["just_retired"],
                "just_retired_at": swap_result["activated_at"],
            }
            if token.defer_prune:
                token.prune_context = prune_context
        if token.state["operation_type"] == "manual_import":
            _summarize_manual(token.state["operation_ref"], scope)
        if prune_context is not None and not token.defer_prune:
            prune_after_sync(prune_context, client=token.client)
    finally:
        token.client.close()


def cancel_sync(token):
    """Known database rollback, and no album bulk was attempted."""
    if token is None:
        return
    try:
        if _is_blue_green(token):
            errors = []
            try:
                token.client.ensure_writable(token.source_index)
            except Exception as exc:
                errors.append(exc)
            try:
                token.client.delete_index(token.state["target_index"])
            except Exception as exc:
                errors.append(exc)
            if errors:
                raise errors[0]
        else:
            _ready(token)
        if token.state["operation_type"] == "manual_import":
            _summarize_manual(token.state["operation_ref"], token.scope)
    except Exception as exc:
        raise SearchIndexPending(
            token.state["operation_ref"], "rollback completed but search gate remains pending"
        ) from exc
    finally:
        token.client.close()


def _project_actions(conn, scope):
    from katrain.web.kifu.search_projection import build_projection_context, project_album_batch

    with Session(bind=conn) as db:
        records = db.query(KifuAlbum).filter(KifuAlbum.id.in_(scope.album_ids)).all() if scope.album_ids else []
        context = build_projection_context(
            db, strict_mode=strict_names_enabled(), records=records, owner_refs=scope.owners, terms=scope.terms
        )
        documents = project_album_batch(context, records)
        existing = {record.id for record in records}
        actions = [{"_op_type": "index", **document} for document in documents]
        actions.extend(
            {"_op_type": "delete", "_id": f"album:{album_id}"} for album_id in sorted(scope.album_ids - existing)
        )
        # Projection owns exact classification IDs, including removal of terms
        # whose last qualified owner was revoked by this transaction.
        actions.extend(context.classification_actions(scope.owners, scope.terms))
        return actions


def sync_ids(engine, album_ids, *, operation_ref=None):
    from katrain.web.kifu.name_batch import _locked_write

    if sync_mode() != "enabled":
        raise ValueError("search repair requires enabled sync mode")
    ids = sorted(set(album_ids))
    if any(type(album_id) is not int or album_id <= 0 for album_id in ids):
        raise ValueError("finite positive album IDs required")
    ref = {"album_ids": ids}
    with _locked_write(engine, search_operation=("sync_ids", ref)):
        pass
    return {"status": "synced", "album_ids": ids}


def sync_batch(engine, batch_id, *, batch_type="name"):
    from katrain.web.kifu.name_batch import _locked_write

    if sync_mode() != "enabled":
        raise ValueError("search repair requires enabled sync mode")
    if batch_type not in {"name", "event"} or type(batch_id) is not int or batch_id <= 0:
        raise ValueError("existing name/event batch ID required")
    kind = "sync_batch" if batch_type == "name" else "sync_event_batch"
    with _locked_write(engine, search_operation=(kind, {"batch_id": batch_id})) as conn:
        if _operation_batch(conn, kind, {"batch_id": batch_id}) is None:
            raise ValueError("original batch not found")
    return {"status": "synced", "batch_id": batch_id}


def recover_pending(engine):
    if sync_mode() != "enabled":
        raise ValueError("search recovery requires enabled sync mode")
    from katrain.web.kifu.name_batch import _locked_write

    prune_context = None
    result = None
    with _locked_write(engine, _search_maintenance=True) as conn:
        client = _writer_client()
        try:
            green, green_state, last_swap, manual_jobs = _recover_active_and_candidates(
                conn, client, unresolved_msg="original operation cannot be resolved"
            )
            for manual_ref, manual_scope, allow_superseded in manual_jobs:
                _finalize_manual_if_pending(conn, manual_ref, scope=manual_scope, allow_superseded=allow_superseded)
            prune_context = last_swap or {
                "active_index": green,
                "just_retired": None,
                "just_retired_at": None,
            }
            result = {"status": "ready", "epoch": green_state["epoch"]}
        finally:
            client.close()
    if prune_context is not None:
        prune_after_sync(prune_context, engine=engine)
    return result


def _atomic_private_json(path, record):
    import json
    from pathlib import Path
    from uuid import uuid4

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for parent in (path.parent, *path.parents):
        if parent.is_symlink():
            raise ValueError("manual import recovery directory must not be a symlink")
    if path.is_symlink():
        raise ValueError("manual import recovery record must not be a symlink")
    temporary = path.with_name("." + path.name + "." + uuid4().hex)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(record, handle, ensure_ascii=False, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if temporary.exists():
            temporary.unlink()


def _load_manual_record_file(path):
    import json
    import stat

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o777 != 0o600 or info.st_size > 256 * 1024:
            raise ValueError("manual import recovery record must be private and bounded")
        return json.load(handle)


def _read_manual_record(ref):
    from pathlib import Path

    if (
        not isinstance(ref, dict)
        or not isinstance(ref.get("record_path"), str)
        or not isinstance(ref.get("input_sha256"), str)
    ):
        raise ValueError("manual import recovery reference is missing")
    path = Path(ref["record_path"])
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("manual import recovery record path is unsafe")
    record = _load_manual_record_file(path)
    if (
        not isinstance(record, dict)
        or record.get("version") != 1
        or record.get("status") != "pending"
        or record.get("input_sha256") != ref["input_sha256"]
        or record.get("record_sha256") != ref.get("record_sha256")
        or canonical_sha256({key: value for key, value in record.items() if key != "record_sha256"})
        != record.get("record_sha256")
        or not isinstance(record.get("source_paths"), list)
        or not 0 < len(record["source_paths"]) <= 500
        or ("run_id" in record and (not isinstance(record["run_id"], str) or not record["run_id"]))
    ):
        raise ValueError("manual import original recovery record changed")
    for row in record["source_paths"]:
        if (
            not isinstance(row, dict)
            or set(row) != {"source_path", "old_album_id"}
            or not isinstance(row["source_path"], str)
            or not row["source_path"]
            or len(row["source_path"]) > 4096
            or row["old_album_id"] is not None
            and (type(row["old_album_id"]) is not int or row["old_album_id"] <= 0)
        ):
            raise ValueError("manual import original source key is invalid")
    return record


def prepare_manual_import(path, input_sha256, source_paths):
    """One CLI recovery record, written before pending or any business mutation.

    This file contains deterministic source keys and previous IDs only. It is
    replaced by a small summary after refresh, never used as a work queue.
    """
    import json
    from pathlib import Path
    from uuid import uuid4

    path = Path(path).absolute()
    if path.exists():
        if path.is_symlink():
            raise ValueError("manual import recovery record path is unsafe")
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("status") != "repaired":
            raise ValueError("unresolved manual import recovery record; repair it before importing")
    if not isinstance(source_paths, list) or not 0 < len(source_paths) <= 500:
        raise ValueError("manual import requires 1 to 500 finite source keys")
    record = {
        "version": 1,
        "status": "pending",
        "run_id": uuid4().hex,
        "input_sha256": input_sha256,
        "source_paths": source_paths,
    }
    record["record_sha256"] = canonical_sha256(record)
    _atomic_private_json(path, record)
    ref = {"record_path": str(path), "input_sha256": input_sha256, "record_sha256": record["record_sha256"]}
    _read_manual_record(ref)
    return ref


def _manual_scope(conn, ref):
    from katrain.web.core.models_db import KifuAlbumSource

    record = _read_manual_record(ref)
    keys = [row["source_path"] for row in record["source_paths"]]
    scope = ChangeScope(album_ids={row["old_album_id"] for row in record["source_paths"] if row["old_album_id"]})
    scope.album_ids.update(conn.scalars(select(KifuAlbum.id).where(KifuAlbum.source_path.in_(keys))))
    scope.album_ids.update(conn.scalars(select(KifuAlbumSource.album_id).where(KifuAlbumSource.origin_path.in_(keys))))
    return _expand_scope(conn, scope)


def _summarize_manual(ref, scope):
    record = _read_manual_record(ref)
    summary = {
        "version": 1,
        "status": "repaired",
        "input_sha256": record["input_sha256"],
        "record_sha256": record["record_sha256"],
        "source_count": len(record["source_paths"]),
        "affected_album_count": len(scope.album_ids),
    }
    if "run_id" in record:
        summary["run_id"] = record["run_id"]
    _atomic_private_json(ref["record_path"], summary)


def repair_manual_import(engine, path):
    """Repair finite current keys without claiming the interrupted import succeeded."""
    import json
    from pathlib import Path
    from katrain.web.kifu.name_batch import _locked_write

    path = Path(path).absolute()
    recover_pending(engine)
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("status") == "repaired":
        return {"status": "repaired", "original_import_status": "unknown"}
    ref = {
        "record_path": str(path),
        "input_sha256": record.get("input_sha256"),
        "record_sha256": record.get("record_sha256"),
    }
    _read_manual_record(ref)
    with _locked_write(engine, search_operation=("manual_import", ref)):
        pass
    return {"status": "repaired", "original_import_status": "unknown"}
