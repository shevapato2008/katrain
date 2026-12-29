"""Transactional import and conditional undo for independently reviewed names."""

from __future__ import annotations

from contextlib import contextmanager
from collections import defaultdict
from datetime import date, datetime, timezone
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

from sqlalchemy import Date, DateTime, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from katrain.web.core.models_db import (
    KifuAlbum, KifuAlbumEventSelection, KifuAlbumSource, KifuEvent, KifuEventAlias, KifuEventName, KifuNameBatch,
    KifuNameChange, KifuNameResearchEvidence, KifuNameSourceRegistry,
    KifuPlayer, KifuPlayerAlias, KifuPlayerName, KifuRawEventName, KifuRawEventValue,
    KifuRawPlayerName, KifuRawPlayerValue, KifuSource,
    KifuPlayerRankHistory, KifuAlbumRankSnapshot,
)
from katrain.web.kifu.identity import normalize_alias
from katrain.web.kifu.name_candidates import (
    ARCHIVE_DESCRIPTION_CATEGORY, ARCHIVE_DESCRIPTION_RAW, ARCHIVE_DESCRIPTION_VERSION,
    CandidateError, archive_description_scope, canonical_sha256, validate_bundle,
)
from katrain.web.kifu.name_composition import base_candidate_sha256
from katrain.web.kifu.name_inventory import ALBUM_COLUMNS, SOURCE_COLUMNS, _hash_row, _selection_supplement
from katrain.web.kifu.name_parse import parse_event, parse_player


class BatchError(ValueError):
    """A bundle cannot safely be applied to the current catalog snapshot."""


_OWNER = {
    "player": (KifuPlayer, KifuPlayerName, "player_id"),
    "event": (KifuEvent, KifuEventName, "event_id"),
    "raw_player": (KifuRawPlayerValue, KifuRawPlayerName, "raw_player_id"),
    "raw_event": (KifuRawEventValue, KifuRawEventName, "raw_event_id"),
}
_OWNER_EVIDENCE_COLUMN = {
    "player": "player_id", "event": "event_id", "raw_player": "raw_player_id", "raw_event": "raw_event_id",
}
_UNDO_TABLES = {model.__tablename__: model.__table__ for model in (
    KifuNameSourceRegistry, KifuNameResearchEvidence, KifuPlayerName, KifuEventName,
    KifuRawPlayerName, KifuRawEventName, KifuPlayer, KifuEvent,
    KifuRawPlayerValue, KifuRawEventValue, KifuAlbum, KifuAlbumEventSelection,
    KifuPlayerRankHistory, KifuAlbumRankSnapshot,
)}
_ADVISORY_LOCK_KEY = 720220261002
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_NUMADATE_CORRECTION_MARKER = "numadate-canonical-first-pass-correction-v1"
_TEAM_RAW = "团体赛"
_TEAM_OWNER_ID = 73686
_TEAM_ALL_IDS_SHA256 = "39fee6c73115534d2c206b0eaa4fc834cb6bc624dafdf147a3955fb09a9ea967"
_TEAM_ELIGIBLE_IDS_SHA256 = "8dc603a8278797dd57a271b76f2316cca40c49ed36465001c8d5d9e77f9605bb"
_TEAM_EXCLUDED_IDS_SHA256 = "84e87533c0b750f6bbae1d9dc2df2b738f1075f9e937e65dce7c82cf91ad074b"
_FIRST_PASS_CORRECTION_CELLS = {
    (13923, "en"): ("長谷川直", "zhang gu chuan zhi", "Hasegawa Sunao", "https://www.goratings.org/en/players/254.html"),
    (13923, "ko"): ("長谷川直", "하세가와 나오", "하세가와 스나오", "https://www.goratings.org/ko/players/254.html"),
    (13939, "en"): ("长谷川直九段", "zhangguchuanzhi", "Hasegawa Sunao", "https://www.goratings.org/en/players/254.html"),
    (13939, "ko"): ("长谷川直九段", "하 구 추아 히", "하세가와 스나오", "https://www.goratings.org/ko/players/254.html"),
    (13938, "en"): ("长谷川直", "Hasegawa Nao", "Hasegawa Sunao", "https://www.goratings.org/en/players/254.html"),
    (13938, "ko"): ("长谷川直", "하세가와 나오", "하세가와 스나오", "https://www.goratings.org/ko/players/254.html"),
    (14379, "cn"): ("黃元俊HwangWonJun", "黄元俊HwangWonJun", "黄元俊", "https://www.foxwq.com/news/11772.html?lang=zh"),
    (14379, "tw"): ("黃元俊HwangWonJun", "黃元俊HwangWonJun", "黃元俊", "https://zh.wikipedia.org/zh-tw/%E5%9C%8D%E6%A3%8B%E6%A3%8B%E5%A3%AB%E5%88%97%E8%A1%A8"),
    (14379, "jp"): ("黃元俊HwangWonJun", "黃元俊HwangWonJun", "黃元俊", "https://www.goratings.org/ja/players/259.html"),
    (14379, "en"): ("黃元俊HwangWonJun", "huang yuan jun HwangWonJun", "Hwang Weonjun", "https://www.goratings.org/en/players/259.html"),
}
_FIRST_PASS_CORRECTION_IDENTITY_URLS = {
    13923: "https://kansaikiin.jp/kisi_prof/hasegawasunao.html",
    13939: "https://kansaikiin.jp/kisi_prof/hasegawasunao.html",
    13938: "https://kansaikiin.jp/kisi_prof/hasegawasunao.html",
    14379: "https://m.baduk.or.kr/record/gisa_info.asp?PRPL_CODE=10000026",
}


def _fail(condition: bool, message: str) -> None:
    if not condition:
        raise BatchError(message)


def _snapshot_parts(conn, *, inventory_format=None) -> tuple[str, dict | None, str]:
    """Recompute the full and base album/source hashes in one transaction."""
    digest = hashlib.sha256()
    for row in conn.execute(select(*ALBUM_COLUMNS).order_by(KifuAlbum.id)):
        _hash_row(digest, b"A", row)
    source_query = (select(*SOURCE_COLUMNS)
                    .join(KifuSource, KifuAlbumSource.source_id == KifuSource.id)
                    .order_by(KifuAlbumSource.id))
    for row in conn.execute(source_query):
        _hash_row(digest, b"S", row)
    base_sha256 = digest.hexdigest()
    selection = _selection_supplement(conn, inventory_format=inventory_format)
    if selection is not None:
        _hash_row(digest, b"E", (selection["selection_format"], selection["sha256"]))
    return digest.hexdigest(), selection, base_sha256


def _snapshot_sha(conn, *, inventory_format=None) -> tuple[str, dict | None]:
    full_sha256, selection, _ = _snapshot_parts(conn, inventory_format=inventory_format)
    return full_sha256, selection


def _catalog_sha(conn) -> str:
    """Hash catalog owners and aliases, including currently unlinked identities."""
    digest = hashlib.sha256()
    for model in (KifuPlayer, KifuEvent, KifuPlayerAlias, KifuEventAlias,
                  KifuRawPlayerValue, KifuRawEventValue):
        table = model.__table__
        # Preserve the pre-pages catalog hash used by already signed bundles.
        # Append-only biography sources are not part of a player's identity.
        columns = (table.c.id, table.c.canonical_name, table.c.created_at) if model is KifuPlayer else (table,)
        for row in conn.execute(select(*columns).order_by(table.c.id)).mappings():
            image = {key: value.isoformat() if isinstance(value, datetime) else value
                     for key, value in row.items()}
            digest.update(model.__tablename__.encode("utf-8") + b":")
            digest.update(canonical_sha256(image).encode("ascii") + b"\n")
    return digest.hexdigest()


def catalog_snapshot_sha(engine) -> str:
    """Produce the v2 catalog supplement hash using only SELECT statements."""
    with engine.connect() as conn:
        return _catalog_sha(conn)


def _approved_name_snapshot(conn) -> list[dict]:
    """Capture complete current approved-name/evidence images in the caller's transaction."""
    from katrain.web.kifu.identity import _approved_names, _qualified_name_rows, _approved_raw_event_names

    def image(model, row):
        return {
            column.name: value.isoformat() if isinstance(value := getattr(row, column.name), datetime) else value
            for column in model.__table__.columns
        }

    snapshot = []
    with Session(bind=conn) as db:
        for kind, (owner_model, name_model, owner_column) in _OWNER.items():
            query = _approved_names(db, name_model, owner_column)
            entities = ()
            if kind.startswith("raw_"):
                query = query.join(owner_model, getattr(name_model, owner_column) == owner_model.id).filter(
                    owner_model.review_status == "approved"
                )
                entities = (owner_model.raw_value,)
            rows = _qualified_name_rows(db, query, name_model, owner_column, *entities)
            composed_ids = {name.id for name, _, *_ in rows if name.decision_kind == "composed"}
            if composed_ids:
                composed_ids = {name.id for name, _, _ in _approved_raw_event_names(db, name_ids=composed_ids)}
            for name, evidence, *_ in rows:
                if name.decision_kind == "composed" and name.id not in composed_ids:
                    continue
                snapshot.append(
                    {
                        "owner": {"kind": kind, "id": getattr(name, owner_column)},
                        "lang": name.lang,
                        "display_name": name.display_name,
                        "decision_kind": name.decision_kind,
                        "review_status": "approved",
                        "name_sha256": canonical_sha256(image(name_model, name)),
                        "evidence_sha256": canonical_sha256(image(KifuNameResearchEvidence, evidence)),
                    }
                )
    return sorted(snapshot, key=lambda row: (row["owner"]["kind"], row["owner"]["id"], row["lang"]))


def orthographic_alias_snapshot(conn):
    """Exact existing player aliases, for collision review; no alias writes."""
    table = KifuPlayerAlias.__table__
    return [
        {"owner": {"kind": "player", "id": row["player_id"]}, "name": row["alias"]}
        for row in conn.execute(select(table).order_by(table.c.id)).mappings()
    ]


def approved_name_snapshot(engine) -> list[dict]:
    """Read the snapshot that finite transliteration reviewers must sign before apply."""
    with engine.connect() as conn:
        return _approved_name_snapshot(conn)


@contextmanager
def _locked_write(engine, *, lock_timeout_ms=None, _emergency_undo=False,
                  search_operation=None, _search_maintenance=False, _table_lock=None):
    """Keep the original writer locks on this connection through ES refresh.

    Session locks survive the real business commit; an uncertain unlock must
    discard the connection instead of returning a possibly locked session.
    """
    from katrain.web.kifu import search_sync

    conn = engine.connect()
    acquired = []
    token = None
    prune_context = None
    commit_started = False
    committed = False
    try:
        if engine.dialect.name == "postgresql":
            conn = conn.execution_options(isolation_level="READ COMMITTED")
            if lock_timeout_ms is not None:
                _fail(type(lock_timeout_ms) is int and 0 < lock_timeout_ms <= 60000, "invalid lock timeout")
                conn.execute(text("SELECT set_config('lock_timeout', :timeout, false)"),
                             {"timeout": f"{lock_timeout_ms}ms"})
            for key in (_ADVISORY_LOCK_KEY, 720220261003):
                try:
                    conn.exec_driver_sql("SELECT pg_advisory_lock(%s)", (key,))
                except BaseException:
                    # A lost response can mean that the server acquired the key.
                    conn.invalidate()
                    raise
                acquired.append(key)
            conn.commit()
        elif engine.dialect.name == "sqlite":
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            if lock_timeout_ms is not None:
                _fail(type(lock_timeout_ms) is int and 0 < lock_timeout_ms <= 60000, "invalid lock timeout")
                conn.exec_driver_sql(f"PRAGMA busy_timeout={lock_timeout_ms}")
            _fail(conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1,
                  "SQLite foreign-key enforcement is required for name batch writes")
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            raise BatchError("Only PostgreSQL and SQLite are supported")
        if not _search_maintenance:
            if search_operation is None:
                _fail(search_sync.sync_mode() != "enabled", "search operation reference is required")
                search_sync.begin_sync(conn, "bootstrap", {})
            else:
                token = search_sync.begin_sync(conn, *search_operation)
                if hasattr(search_sync, "SyncToken") and isinstance(token, search_sync.SyncToken):
                    token.defer_prune = True
        if engine.dialect.name == "postgresql":
            # Finish only the lock/read transaction, before business table locks.
            conn.commit()
            conn.begin()
            if lock_timeout_ms is not None:
                conn.execute(text("SELECT set_config('lock_timeout', :timeout, true)"),
                             {"timeout": f"{lock_timeout_ms}ms"})
            conn.exec_driver_sql(_table_lock or (
                "LOCK TABLE kifu_albums, kifu_album_sources, kifu_sources, "
                "kifu_players, kifu_events, kifu_player_aliases, kifu_event_aliases, "
                "kifu_raw_player_values, kifu_raw_event_values, "
                "kifu_player_names, kifu_event_names, kifu_raw_player_names, kifu_raw_event_names, "
                "kifu_name_research_evidence, kifu_name_source_registry, kifu_name_batches, kifu_name_changes, "
                "kifu_album_event_selections, kifu_event_selection_batches IN SHARE ROW EXCLUSIVE MODE"
            ))
        yield conn
        commit_started = True
        conn.commit()
        committed = True
        try:
            search_sync.finish_sync(conn, token)
        finally:
            if token is not None:
                prune_context = getattr(token, "prune_context", None)
        token = None
    except BaseException as exc:
        if not commit_started:
            conn.rollback()
            search_sync.cancel_sync(token)
            token = None
        elif not committed and token is not None:
            # A failed COMMIT response is not proof of rollback. Original native
            # receipt/journal resolves this pending operation on the next entry.
            token.client.close()
            token = None
            raise search_sync.SearchIndexPending(search_operation[1], "database commit outcome is unknown") from exc
        raise
    finally:
        try:
            if acquired and not conn.invalidated:
                # Projection SELECTs may have opened another read transaction.
                conn.rollback()
                for key in reversed(acquired):
                    released = conn.exec_driver_sql("SELECT pg_advisory_unlock(%s)", (key,)).scalar_one()
                    if released is not True:
                        conn.invalidate()
                        break
                if not conn.invalidated:
                    if lock_timeout_ms is not None:
                        conn.exec_driver_sql("RESET lock_timeout")
                    conn.commit()
        except BaseException:
            conn.invalidate()
            raise
        finally:
            conn.close()
        if prune_context is not None:
            search_sync.prune_after_sync(prune_context, engine=engine)


def _primary_key(table):
    return table.c.album_id if table.name == KifuAlbumEventSelection.__tablename__ else table.c.id


def _image(conn, table, row_id: int) -> dict | None:
    row = conn.execute(select(table).where(_primary_key(table) == row_id)).mappings().one_or_none()
    if row is None:
        return None
    return {key: value.isoformat() if isinstance(value, (datetime, date)) else value for key, value in row.items()}


def _team_raw_scope(conn) -> dict:
    """Freeze the one approved mixed raw scope, including complete album and source-link images."""
    def image(row):
        return {key: value.isoformat() if isinstance(value, datetime) else value for key, value in row.items()}

    albums = [image(row) for row in conn.execute(select(KifuAlbum.__table__).where(
        KifuAlbum.event == _TEAM_RAW).order_by(KifuAlbum.id)).mappings()]
    all_ids = [album["id"] for album in albums]
    eligible_ids = [album["id"] for album in albums if album["event_id"] is None]
    excluded_ids = [album["id"] for album in albums if album["event_id"] == 73]
    _fail(len(all_ids) == 324 and canonical_sha256(all_ids) == _TEAM_ALL_IDS_SHA256
          and len(eligible_ids) == 294 and canonical_sha256(eligible_ids) == _TEAM_ELIGIBLE_IDS_SHA256
          and len(excluded_ids) == 30 and canonical_sha256(excluded_ids) == _TEAM_EXCLUDED_IDS_SHA256
          and len(eligible_ids) + len(excluded_ids) == len(all_ids)
          and all(album["duplicate_of_id"] is None and album["list_hidden_reason"] is None for album in albums),
          "team raw title partition differs from the fixed 324/294/30 scope")
    selected = conn.scalar(select(KifuAlbumEventSelection.album_id).where(or_(
        KifuAlbumEventSelection.album_id.in_(all_ids),
        KifuAlbumEventSelection.selected_raw == _TEAM_RAW)).limit(1))
    _fail(selected is None, "team raw title gained selected event scope")
    links = [image(row) for row in conn.execute(select(KifuAlbumSource.__table__).where(
        KifuAlbumSource.album_id.in_(all_ids)).order_by(KifuAlbumSource.album_id, KifuAlbumSource.id)).mappings()]
    by_album = defaultdict(list)
    for link in links:
        by_album[link["album_id"]].append(link)
    _fail(len(links) == len(by_album) == 324, "team raw title source links differ from captured scope")
    rows = [{"album": album, "source_links": by_album[album["id"]]} for album in albums]
    review_scope = {"version": "team1-fixed-mixed-scope-v1", "all_count": 324, "eligible_count": 294,
                    "excluded_linked_count": 30, "excluded_event_id": 73,
                    "all_ids_sha256": _TEAM_ALL_IDS_SHA256,
                    "eligible_ids_sha256": _TEAM_ELIGIBLE_IDS_SHA256,
                    "excluded_linked_ids_sha256": _TEAM_EXCLUDED_IDS_SHA256,
                    "album_scope_sha256": canonical_sha256(rows)}
    return {"rows": rows, "all_ids": all_ids, "review_scope": review_scope}


def _name_preimage_sha256(conn, owner: dict, lang: str) -> str | None:
    """Hash the complete existing name row, or record that no row exists."""
    _owner_model, name_model, owner_column = _OWNER[owner["kind"]]
    table = name_model.__table__
    row_id = conn.scalar(select(table.c.id).where(
        table.c[owner_column] == owner["id"], table.c.lang == lang))
    return canonical_sha256(_image(conn, table, row_id)) if row_id is not None else None


def name_preimage_sha256(engine, owner: dict, lang: str) -> str | None:
    """Capture a read-only name preimage before an independently reviewed bundle is signed."""
    _fail(owner.get("kind") in _OWNER and type(owner.get("id")) is int and owner["id"] > 0,
          "existing name owner ID required")
    with engine.connect() as conn:
        return _name_preimage_sha256(conn, owner, lang)


def _raw_player_source_meaning_sha256(research: dict) -> str:
    """Pin the original literal and generation basis while allowing a new finite scope."""
    return canonical_sha256({key: research.get(key) for key in (
        "original_name", "original_language", "source_input", "generation")})


@lru_cache(maxsize=1)
def _quarantined_raw_player_preimages() -> dict:
    """The 121 status-only QA changes, bound to their TEST and PROD row preimages."""
    record = json.loads((Path(__file__).parent / "data" / "kifu_firstpass_quarantine_712.json").read_text())
    return {(cell["raw_player_id"], cell["lang"]): frozenset(cell["review_name_sha256"])
            for cell in record["cells"]}


def _check_first_pass_correction(conn, candidate: dict, registry: dict | None,
                                 prior_proofs: dict | None = None) -> None:
    """Validate a reviewed display correction or unchanged raw-player scope refresh."""
    from katrain.web.kifu.name_evidence import EvidenceError, _validate_check
    from katrain.web.kifu.name_first_pass import persisted_eligible

    owner, lang = candidate["owner"], candidate["lang"]
    marker = candidate.get("first_pass_correction")
    if isinstance(marker, dict) and marker.get("version") == _NUMADATE_CORRECTION_MARKER:
        _check_numadate_first_pass_correction(conn, candidate, marker, prior_proofs)
        return
    if isinstance(marker, dict) and marker.get("version") == "generated-raw-event-semantic-correction-v1":
        _check_generated_raw_correction(conn, candidate, marker, prior_proofs, owner_kind="raw_event")
        return
    if isinstance(marker, dict) and marker.get("version") == "generated-raw-player-scope-refresh-v1":
        _check_generated_raw_correction(conn, candidate, marker, prior_proofs,
                                        owner_kind="raw_player", scope_refresh=True)
        return
    if isinstance(marker, dict) and marker.get("version") == "generated-raw-event-scope-refresh-v1":
        _check_generated_raw_correction(conn, candidate, marker, prior_proofs,
                                       owner_kind="raw_event", scope_refresh=True)
        return
    if isinstance(marker, dict) and marker.get("version") == "generated-raw-player-semantic-correction-v1":
        _check_generated_raw_correction(conn, candidate, marker, prior_proofs, owner_kind="raw_player")
        return
    allowed = _FIRST_PASS_CORRECTION_CELLS.get((owner.get("id"), lang)) if owner.get("kind") == "raw_player" else None
    _fail(allowed is not None and isinstance(marker, dict) and set(marker) == {
        "version", "prior_batch_id", "prior_name_revision", "prior_candidate_sha256",
        "prior_evidence_sha256", "source_check",
    } and marker["version"] == "bounded-first-pass-correction-712-v1"
          and type(marker["prior_batch_id"]) is int and marker["prior_batch_id"] > 0
          and type(marker["prior_name_revision"]) is int and marker["prior_name_revision"] > 0
          and all(isinstance(marker[key], str) and _SHA256.fullmatch(marker[key])
                  for key in ("prior_candidate_sha256", "prior_evidence_sha256")),
          "first-pass correction is outside the reviewed 712 scope")
    raw, old_display, new_display, source_url = allowed
    _fail(candidate.get("generation_rule_version") == "user_authorized_first_pass_v1"
          and candidate.get("decision_kind") == "generated"
          and candidate.get("raw_value") == raw and candidate.get("display_name") == new_display
          and candidate.get("review_status") == "approved" and registry is not None,
          "first-pass correction rule, source, or reviewed target differs")
    check = marker["source_check"]
    sources = {source["id"]: source for source in registry["sources"]}
    _fail(isinstance(check, dict) and check.get("status") == "found"
          and check.get("candidate_name") == new_display and check.get("url") == source_url
          and _FIRST_PASS_CORRECTION_IDENTITY_URLS[owner["id"]] in check.get("identity_basis", "")
          and sources.get(check.get("source_id"), {}).get("tier") in {
              "official", "language_go", "wikipedia_article", "encyclopedia"
          },
          "first-pass correction authority source differs")
    try:
        _validate_check(check, owner, registry["language_tags"][lang], sources)
    except (EvidenceError, KeyError, TypeError) as exc:
        raise BatchError(f"first-pass correction source invalid: {exc}") from exc
    capture_time = datetime.fromisoformat(check["fetched_at"].replace("Z", "+00:00"))
    _fail(datetime.fromisoformat(candidate["produced_at"].replace("Z", "+00:00")) >= capture_time
          and datetime.fromisoformat(candidate["reviewed_at"].replace("Z", "+00:00")) >= capture_time,
          "first-pass correction production or review predates authority source")

    table = KifuRawPlayerName.__table__
    current = conn.execute(select(table).where(table.c.raw_player_id == owner["id"],
                                               table.c.lang == lang)).mappings().one_or_none()
    _fail(current is not None and current["display_name"] == old_display
          and current["revision"] == marker["prior_name_revision"]
          and current["status"] == "verified" and current["evidence_id"] is not None,
          "first-pass correction old live name or revision differs")
    name = _image(conn, table, current["id"])
    _fail(candidate.get("name_preimage_sha256") == canonical_sha256(name),
          "first-pass correction name preimage changed")
    evidence = _image(conn, KifuNameResearchEvidence.__table__, current["evidence_id"])
    payload = evidence.get("research_payload") if evidence else None
    _fail(evidence is not None and canonical_sha256(evidence) == marker["prior_evidence_sha256"]
          and isinstance(payload, dict) and set(payload) == {
              "candidate", "research", "first_pass", "raw_display_scope"
          } and isinstance(payload.get("candidate"), dict)
          and "first_pass_correction" not in payload["candidate"]
          and canonical_sha256(payload["candidate"]) == marker["prior_candidate_sha256"],
          "first-pass correction old evidence or provenance differs")
    proof = payload["first_pass"]
    _fail(isinstance(proof, dict) and proof.get("batch_id") == marker["prior_batch_id"],
          "first-pass correction old batch proof differs")
    batch = _image(conn, KifuNameBatch.__table__, marker["prior_batch_id"])
    artifact = batch.get("reviewed_artifact") if batch else None
    prior_bundle = artifact.get("bundle") if isinstance(artifact, dict) else None
    _fail(isinstance(prior_bundle, dict) and batch["bundle_sha256"] == canonical_sha256(prior_bundle),
          "first-pass correction old signed bundle differs")
    changes = {(change["target_table"], change["target_row_id"]): dict(change) for change in
               conn.execute(select(KifuNameChange.__table__).where(
                   KifuNameChange.batch_id == marker["prior_batch_id"])).mappings()}
    batch_members = ({canonical_sha256(item) for item in prior_bundle.get("candidates", ())},
                     set(artifact.get("research_hashes", ())))
    old_owner = _image(conn, KifuRawPlayerValue.__table__, owner["id"])
    _fail(old_owner is not None and old_owner["raw_value"] == raw
          and persisted_eligible(name, evidence, "raw_player", old_owner, batch, changes,
                                 batch_members=batch_members),
          "first-pass correction old name lacks complete generated journal proof")


def _check_numadate_first_pass_correction(conn, candidate: dict, marker: dict,
                                         prior_proofs: dict | None) -> None:
    """Only the prevalidated, same-connection correction can replace these cells."""
    hash_keys = {"identity_transition_sha256", "name_preimage_sha256", "prior_evidence_sha256",
                 "prior_candidate_sha256", "prior_bundle_sha256", "owner_before_sha256",
                 "owner_after_sha256", "source_input_sha256"}
    integer_keys = {"prior_evidence_id", "prior_batch_id", "prior_revision"}
    _fail(set(marker) == {"version", "player_id", "lang"} | hash_keys | integer_keys
          and candidate.get("owner") == {"kind": "player", "id": 5364}
          and candidate.get("lang") in {"cn", "tw", "en", "ko"}
          and type(marker.get("player_id")) is int and marker["player_id"] == 5364
          and marker.get("lang") == candidate["lang"]
          and marker.get("name_preimage_sha256") == candidate.get("name_preimage_sha256")
          and candidate.get("decision_kind") == "generated"
          and candidate.get("generation_rule_version") == "user_authorized_first_pass_v1"
          and candidate.get("review_status") == "approved"
          and all(type(marker[key]) is int and marker[key] > 0 for key in integer_keys)
          and all(isinstance(marker[key], str) and _SHA256.fullmatch(marker[key]) for key in hash_keys),
          "canonical correction is outside the reviewed player5364 generated scope")
    _fail(isinstance(prior_proofs, dict) and prior_proofs.get("_numadate_canonical_correction") is not None,
          "Numadate trusted correction context is required")
    # The serialized marker and proof hashes are not authority. The operator
    # checks its private operation-local context against this exact connection,
    # independently reviewed transition, candidates and original journal proof.
    from katrain.web.kifu.numadate_canonical_correction import _validate_name_correction_context
    try:
        verified_marker = _validate_name_correction_context(conn, prior_proofs, candidate)
    except ValueError as exc:
        raise BatchError(f"Numadate trusted correction context invalid: {exc}") from exc
    _fail(verified_marker == marker, "Numadate trusted correction context marker differs")


def _check_generated_raw_correction(conn, candidate: dict, marker: dict,
                                    prior_proofs: dict | None = None, *, owner_kind: str,
                                    scope_refresh: bool = False) -> None:
    """Revise a generated literal with its exact prior journal and a new approved scope."""
    from katrain.web.kifu.name_first_pass import VERSION, persisted_eligible

    owner, lang = candidate["owner"], candidate["lang"]
    refresh = scope_refresh
    player_correction = owner_kind == "raw_player" and not refresh
    label = (f"generated {owner_kind.replace('_', '-')} scope refresh" if refresh else
             "generated raw-player correction" if player_correction else "generated raw-event correction")
    extra_keys = {"source_meaning_sha256"} if refresh else set()
    _fail(set(marker) == {
        "version", "owner", "lang", "raw_value", "name_preimage_sha256",
        "prior_name_revision", "prior_candidate_sha256", "prior_evidence_sha256",
        "prior_batch_id", "prior_bundle_sha256",
    } | extra_keys and owner.get("kind") == owner_kind and marker["owner"] == owner
          and marker["lang"] == lang and marker["raw_value"] == candidate.get("raw_value")
          and marker["name_preimage_sha256"] == candidate.get("name_preimage_sha256")
          and candidate.get("decision_kind") == "generated"
          and candidate.get("generation_rule_version") == VERSION
          and candidate.get("review_status") == "approved"
          and all(type(marker[key]) is int and marker[key] > 0
                  for key in ("prior_name_revision", "prior_batch_id"))
          and all(isinstance(marker[key], str) and _SHA256.fullmatch(marker[key])
                  for key in {"name_preimage_sha256", "prior_candidate_sha256",
                              "prior_evidence_sha256", "prior_bundle_sha256"} | extra_keys),
          f"{label} marker or target differs")
    owner_model, name_model, owner_column = _OWNER[owner_kind]
    table = name_model.__table__
    current = conn.execute(select(table).where(table.c[owner_column] == owner["id"],
                                               table.c.lang == lang)).mappings().one_or_none()
    _fail(current is not None and current["status"] in ({"verified", "review"} if player_correction else {"verified"})
          and current["decision_kind"] == "generated"
          and current["generation_rule_version"] == VERSION
          and current["revision"] == marker["prior_name_revision"]
          and current["evidence_id"] is not None,
          f"{label} old live name or revision differs")
    if refresh:
        _fail(candidate.get("display_name") == current["display_name"],
              f"{label} cannot change display")
    name = _image(conn, table, current["id"])
    _fail(canonical_sha256(name) == marker["name_preimage_sha256"],
          f"{label} name preimage changed")
    quarantined = player_correction and name["status"] == "review"
    if quarantined:
        _fail(marker["name_preimage_sha256"] in _quarantined_raw_player_preimages().get((owner["id"], lang), ()),
              "generated raw-player correction is outside the recorded QA quarantine preimages")
    evidence = _image(conn, KifuNameResearchEvidence.__table__, current["evidence_id"])
    _fail(evidence is not None and evidence["review_status"] == "approved"
          and evidence["decision_kind"] == "generated"
          and evidence["generation_rule_version"] == VERSION
          and canonical_sha256(evidence) == marker["prior_evidence_sha256"],
          f"{label} old evidence or status differs")
    payload = evidence.get("research_payload")
    old_candidate = payload.get("candidate") if isinstance(payload, dict) else None
    proof = payload.get("first_pass") if isinstance(payload, dict) else None
    _fail(isinstance(old_candidate, dict) and isinstance(proof, dict)
          and canonical_sha256(old_candidate) == marker["prior_candidate_sha256"]
          and proof.get("batch_id") == marker["prior_batch_id"],
          f"{label} old candidate or batch proof differs")
    proof_key = (marker["prior_batch_id"], marker["prior_bundle_sha256"])
    prior_proof = prior_proofs.get(proof_key) if prior_proofs is not None else None
    if prior_proof is None:
        batch = _image(conn, KifuNameBatch.__table__, marker["prior_batch_id"])
        artifact = batch.get("reviewed_artifact") if batch else None
        bundle = artifact.get("bundle") if isinstance(artifact, dict) else None
        _fail(batch is not None and batch["status"] == "applied"
              and isinstance(bundle, dict)
              and batch["bundle_sha256"] == marker["prior_bundle_sha256"] == canonical_sha256(bundle),
              f"{label} prior signed bundle differs")
        members = ({canonical_sha256(item) for item in bundle.get("candidates", ())},
                   set(artifact.get("research_hashes", ())))
        prior_proof = (batch, members)
        if prior_proofs is not None:
            prior_proofs[proof_key] = prior_proof
    batch, members = prior_proof
    changes = {(change["target_table"], change["target_row_id"]): dict(change) for change in
               conn.execute(select(KifuNameChange.__table__).where(
                   KifuNameChange.batch_id == marker["prior_batch_id"],
                   or_(
                       (KifuNameChange.target_table == name_model.__tablename__)
                       & (KifuNameChange.target_row_id == name["id"]),
                       (KifuNameChange.target_table == KifuNameResearchEvidence.__tablename__)
                       & (KifuNameChange.target_row_id == evidence["id"]),
                   ))).mappings()}
    live_owner = _image(conn, owner_model.__table__, owner["id"])
    # QA changed status only. Check that exact original creation without modifying history.
    original_name = {**name, "status": "verified"} if quarantined else name
    _fail(live_owner is not None and live_owner["raw_value"] == marker["raw_value"]
          and persisted_eligible(original_name, evidence, owner_kind, live_owner, batch, changes,
                                 batch_members=members),
          f"{label} lacks current generated journal proof")
    if refresh:
        _fail(marker["source_meaning_sha256"] == _raw_player_source_meaning_sha256(payload["research"]),
              "generated raw-player scope refresh original source meaning differs")


def _check_name_preimages(conn, candidates: list[dict], registry: dict | None = None,
                          prior_proofs: dict | None = None) -> None:
    from katrain.web.kifu.name_first_pass import VERSION as FIRST_PASS_VERSION
    if prior_proofs is None:
        prior_proofs = {}
    for candidate in candidates:
        if candidate["decision_kind"] == "composed":
            capture = candidate.get("preimage_binding", {}).get("capture_sha256")
            _fail(isinstance(capture, str) and _SHA256.fullmatch(capture) is not None,
                  "composed name preimage requires capture SHA-256")
        _fail("name_preimage_sha256" in candidate, "name preimage is missing from reviewed candidate")
        expected = candidate["name_preimage_sha256"]
        if candidate.get("generation_rule_version") == "nikl-zh-ko-personal-name-v1":
            _fail(expected is None, "Chinese generated name requires an empty target")
        _fail(expected is None or (isinstance(expected, str) and _SHA256.fullmatch(expected) is not None),
              "name preimage must be null or a lowercase SHA-256")
        owner = candidate["owner"]
        if "ref" in owner:
            _fail(expected is None and "first_pass_correction" not in candidate,
                  "new owner name preimage must be absent")
            continue
        actual = _name_preimage_sha256(conn, owner, candidate["lang"])
        _fail(actual == expected, f"name preimage changed: {_owner_ref(owner)}:{candidate['lang']}")
        if "first_pass_correction" in candidate:
            _check_first_pass_correction(conn, candidate, registry, prior_proofs)
        if candidate.get("generation_rule_version") == FIRST_PASS_VERSION:
            _owner_model, name_model, owner_column = _OWNER[owner["kind"]]
            target = conn.execute(select(name_model.__table__).where(
                name_model.__table__.c[owner_column] == owner["id"],
                name_model.lang == candidate["lang"])).mappings().one_or_none()
            _fail("first_pass_correction" in candidate or target is None
                  or target["status"] != "verified" and target["evidence_id"] is None,
                  "first pass cannot replace verified or evidence-backed name")


def _check_first_pass_sources(conn, candidates: list[dict], research_by_hash: dict[str, dict], owners: list[dict]) -> None:
    """Bind every generated source to the current complete owner/source images."""
    from katrain.web.kifu.name_first_pass import (
        VERSION, RECORD_LABEL_MODE, READABLE_RAW_CATEGORIES, eligible_damaged_nec_title, eligible_record_label, raw_scope_rows_many,
        raw_player_scope_live,
    )

    raw_values = {research_by_hash[candidate["research_sha256"]]["source_input"]["text"]
                  for candidate in candidates if candidate.get("generation_rule_version") == VERSION
                  and candidate["owner"]["kind"] == "raw_event"}
    raw_scopes = raw_scope_rows_many(conn, raw_values)
    raw_player_occurrences = {}

    for candidate in candidates:
        if candidate.get("generation_rule_version") != VERSION:
            continue
        research = research_by_hash.get(candidate.get("research_sha256"))
        _fail(isinstance(research, dict), "first-pass research missing")
        source = research["source_input"]
        owner = candidate["owner"]
        _fail("id" in owner and source["owner"] == owner, "first-pass source owner differs")
        owner_model, name_model, owner_column = _OWNER[owner["kind"]]
        live_owner = _image(conn, owner_model.__table__, owner["id"])
        _fail(live_owner is not None and canonical_sha256(live_owner) == source["owner_preimage_sha256"],
              "first-pass source owner changed")
        kind = source["kind"]
        marker = candidate.get("first_pass_correction")
        if isinstance(marker, dict) and marker.get("version") == _NUMADATE_CORRECTION_MARKER:
            _fail(kind == "catalog_canonical" and owner == {"kind": "player", "id": 5364}
                  and marker.get("owner_after_sha256") == source["owner_preimage_sha256"]
                  and marker.get("source_input_sha256") == canonical_sha256(source),
                  "canonical correction generated source differs from the new owner")
        if isinstance(marker, dict) and marker.get("version") == "generated-raw-event-semantic-correction-v1":
            _fail(kind == "raw_event_literal" and research["generation"].get("method") == "translation",
                  "generated raw-event correction needs literal translation research")
        if isinstance(marker, dict) and marker.get("version") in {
                "generated-raw-player-scope-refresh-v1", "generated-raw-event-scope-refresh-v1"}:
            _fail(kind == f"{owner['kind']}_literal"
                  and _raw_player_source_meaning_sha256(research) == marker.get("source_meaning_sha256"),
                  "generated raw scope refresh source meaning changed")
        if isinstance(marker, dict) and marker.get("version") == "generated-raw-player-semantic-correction-v1":
            _fail(kind == "raw_player_literal", "generated raw-player correction needs literal research")
        if kind == "catalog_canonical":
            _fail(live_owner["canonical_name"] == source["text"], "first-pass canonical source changed")
        elif kind == "raw_event_literal":
            _fail(live_owner["raw_value"] == source["text"], "first-pass raw source changed")
            record_mode = research["generation"].get("submode") == RECORD_LABEL_MODE
            _fail(eligible_record_label(research, live_owner["category"]) if record_mode else (
                (live_owner["category"] in READABLE_RAW_CATEGORIES
                 and parse_event(source["text"], None).category in READABLE_RAW_CATEGORIES)
                or (eligible_damaged_nec_title(research, live_owner["category"])
                    and parse_event(source["text"], None).category == "corrupt_data")),
                  "first-pass raw source is classified as a program, generic, damaged or archive value")
            _fail(research["raw_scope"]["slots"] == raw_scopes[source["text"]],
                  "first-pass raw occurrence scope changed")
        elif kind == "raw_player_literal":
            _fail(live_owner["raw_value"] == source["text"] and live_owner["category"] == "readable_unlinked"
                  and live_owner["review_status"] in {"pending", "approved"}
                  and parse_player(source["text"], None).category == "readable_unlinked",
                  "first-pass raw player source changed or is not readable")
            declaration = next((item for item in owners if item.get("owner") == owner), None)
            scope = declaration.get("raw_display_scope") if isinstance(declaration, dict) else None
            if source["text"] not in raw_player_occurrences:
                raw_player_occurrences[source["text"]] = list(conn.scalars(
                    select(KifuAlbum.id).where(or_(KifuAlbum.player_black == source["text"],
                                                   KifuAlbum.player_white == source["text"])).order_by(KifuAlbum.id)))
            occurrence_ids = raw_player_occurrences[source["text"]]
            _fail(isinstance(declaration, dict) and declaration.get("occurrence_album_ids") == occurrence_ids
                  and declaration.get("occurrence_sha256") == canonical_sha256(occurrence_ids),
                  "first-pass raw player complete occurrences changed")
            _fail(isinstance(scope, dict) and canonical_sha256(scope) == research["raw_display_scope_sha256"]
                  and candidate.get("raw_display_scope_sha256") == research["raw_display_scope_sha256"]
                  and raw_player_scope_live(conn, scope),
                  "first-pass raw player public unlinked scope changed")
        else:
            source_name = _image(conn, name_model.__table__, source["name_id"])
            _fail(source_name is not None and source_name[owner_column] == owner["id"]
                  and source_name["lang"] == source["lang"] and source_name["display_name"] == source["text"]
                  and source_name["status"] == "verified"
                  and canonical_sha256(source_name) == source["name_preimage_sha256"],
                  "first-pass locale source changed")
            evidence = _image(conn, KifuNameResearchEvidence.__table__, source_name["evidence_id"])
            _fail(evidence is not None and evidence[owner_column] == owner["id"]
                  and evidence["review_status"] == "approved"
                  and canonical_sha256(evidence) == source["evidence_preimage_sha256"],
                  "first-pass locale evidence changed")


def _check_verified_sources(conn, evidence_records):
    from katrain.web.kifu.name_orthographic import verified_source_live

    for anchor in evidence_records:
        if anchor.get("evidence_kind") == "primary_orthographic":
            _fail(verified_source_live(conn, anchor), "verified source preimage or creation proof changed")
        elif anchor.get("source_basis") == "normative_zh_ko_v1":
            for source in anchor["positive_zh_ko"]["source_anchors"]:
                _fail(source.get("content", {}).get("reference_kind") in {
                    "verified_chinese_display", "verified_english_display"
                } and verified_source_live(conn, source),
                      "Chinese source preimage or creation proof changed")


def _values_for_table(table, image: dict) -> dict:
    values = dict(image)
    for key, value in values.items():
        if value is not None and isinstance(table.c[key].type, DateTime):
            values[key] = datetime.fromisoformat(value)
        elif value is not None and isinstance(table.c[key].type, Date):
            values[key] = date.fromisoformat(value)
    return values


def _insert(conn, model, values: dict) -> tuple[int, dict]:
    table = model.__table__
    result = conn.execute(table.insert().values(**values))
    row_id = result.inserted_primary_key[0]
    return row_id, _image(conn, table, row_id)


def _record_change(conn, batch_id: int, sequence: int, model, row_id: int,
                   before: dict | None, after: dict | None) -> None:
    conn.execute(KifuNameChange.__table__.insert().values(
        batch_id=batch_id, sequence=sequence, target_table=model.__tablename__, target_row_id=row_id,
        before_image=before, after_image=after))


def _prevalidate(
    bundle: dict, registry: dict, inventory: dict, evidence_records: list[dict], *, approved_snapshot=None
) -> dict:
    _fail(bundle.get("bundle_format") in {2, 3, 4} or not bundle.get("album_links"),
          "album identity links require bundle format 2, 3 or 4")
    try:
        report = validate_bundle(
            bundle, registry, inventory, evidence_records, approved_name_snapshot=approved_snapshot
        )
    except CandidateError as exc:
        raise BatchError(str(exc)) from exc
    _fail(report["ready"], "bundle has missing, unreviewed, rejected or conflicting name decisions: "
          + "; ".join(report["errors"][:5]))
    _fail(report["write_ready"], "bundle name preimages are not write-ready: "
          + "; ".join(report["write_errors"][:5]))
    if bundle.get("bundle_format") == 4:
        referenced = sorted(row["research_sha256"] for row in bundle["candidates"]
                            if row.get("research_sha256"))
        referenced.extend(
            sorted(
                {
                    row["source_anchor_sha256"]
                    for row in bundle["candidates"]
                    if row.get("decision_kind") == "transliterated"
                }
            )
        )
        referenced.sort()
        supplied = sorted(canonical_sha256(row) for row in evidence_records)
        _fail(supplied == referenced, "unreferenced research or missing candidate evidence in v4 bundle")
    return report


def _check_snapshot(conn, inventory: dict) -> tuple[dict[str, set[int]], dict[int, set[int]]]:
    _fail(inventory.get("inventory_format") in {2, 3, 4}, "inventory format 2, 3 or 4 required")
    actual_database = conn.engine.url.render_as_string(hide_password=True)
    _fail(inventory.get("database_identifier") in {None, actual_database},
          "inventory database identifier differs from target database")
    actual, selection, base_sha256 = _snapshot_parts(conn, inventory_format=inventory["inventory_format"])
    if inventory["inventory_format"] == 4:
        _fail(base_sha256 == inventory.get("base_sha256"), "base album/source snapshot changed")
    _fail((selection is None and inventory["inventory_format"] == 2)
          or (selection is not None and inventory["inventory_format"] in {3, 4}
              and selection == inventory.get("event_selection")),
          "event selection supplement changed")
    _fail(actual == inventory.get("sha256"), f"full database snapshot changed: expected {inventory.get('sha256')}, got {actual}")
    selected_scope = defaultdict(set)
    selected_events = defaultdict(set)
    for row in selection["rows"] if selection is not None else ():
        album_id, raw = row[:2]
        selected_scope[raw].add(album_id)
        if inventory["inventory_format"] == 4 and row[7] is not None:
            selected_events[row[7]].add(album_id)
    return selected_scope, selected_events


def _check_catalog(conn, bundle: dict) -> None:
    if bundle["bundle_format"] in {2, 3, 4} or bundle.get("primary_orthographic") is not None:
        actual = _catalog_sha(conn)
        _fail(actual == bundle["catalog_sha256"],
              f"catalog supplement snapshot changed: expected {bundle['catalog_sha256']}, got {actual}")


def _owner_ref(owner: dict) -> str:
    return f"{owner['kind']}:@{owner['ref']}" if "ref" in owner else f"{owner['kind']}:{owner['id']}"


def _reviewed_collision(declaration: dict) -> bool:
    review = declaration.get("alias_collision_review")
    return bool(isinstance(review, dict) and review.get("status") == "approved"
                and review.get("producer_id") and review.get("producer_model")
                and review.get("reviewer_id") and review.get("reviewer_model")
                and review["reviewer_id"] != review["producer_id"]
                and review.get("basis") and review.get("source_urls"))


def _check_owner_manifest(conn, bundle: dict) -> None:
    proposed_names = defaultdict(list)
    for declaration in bundle["owners"]:
        owner = declaration["owner"]
        kind = owner["kind"]
        model = _OWNER[kind][0]
        table = model.__table__
        if "id" in owner:
            current = _image(conn, table, owner["id"])
            _fail(current is not None, f"owner preimage missing: {_owner_ref(owner)}")
            expected = declaration["preimage"]
            _fail(all(current.get(key) == value for key, value in expected.items()),
                  f"owner catalog preimage differs: {_owner_ref(owner)}")
        else:
            created = declaration["create"]
            if kind in {"player", "event"}:
                _fail(set(created) == {"canonical_name"}, "new identity create fields not allowlisted")
                target = normalize_alias(created["canonical_name"])
                for earlier in proposed_names[(kind, target)]:
                    _fail(_reviewed_collision(declaration) and _reviewed_collision(earlier),
                          f"new identities share a normalized canonical name: {_owner_ref(owner)}")
                proposed_names[(kind, target)].append(declaration)
                canonical_collision = any(normalize_alias(value) == target for value in conn.scalars(
                    select(model.canonical_name)))
                alias_model = KifuPlayerAlias if kind == "player" else KifuEventAlias
                alias_collision = any(normalize_alias(value) == target for value in conn.scalars(
                    select(alias_model.alias)))
                _fail(not (canonical_collision or alias_collision) or _reviewed_collision(declaration),
                      f"new identity alias collision needs independent review: {_owner_ref(owner)}")
            else:
                archive = (kind == "raw_event" and created.get("raw_value") == ARCHIVE_DESCRIPTION_RAW
                           and created.get("category") == ARCHIVE_DESCRIPTION_CATEGORY
                           and created.get("parser_version") == ARCHIVE_DESCRIPTION_VERSION)
                _fail(set(created) == ({"raw_value", "category", "parser_version"} if archive
                                      else {"raw_value", "category"}), "new raw create fields not allowlisted")
                parsed = (parse_player(created["raw_value"], None) if kind == "raw_player"
                          else parse_event(created["raw_value"], None))
                _fail(archive or created["category"] == parsed.category,
                      f"new raw category differs from conservative parser: {_owner_ref(owner)}")
                existing = conn.scalar(select(model.id).where(model.raw_value == created["raw_value"]).limit(1))
                _fail(existing is None, f"new raw value already exists: {_owner_ref(owner)}")


def _check_album_links(conn, bundle: dict) -> None:
    raw_scope_cache = {}
    source_batch_cache = {}
    if bundle["bundle_format"] == 4:
        from katrain.web.kifu.event_selection import _raw_scope_sha256

    for link in bundle["album_links"]:
        album = conn.execute(select(KifuAlbum).where(KifuAlbum.id == link["album_id"])).mappings().one_or_none()
        _fail(album is not None, f"album link row vanished: {link['album_id']}")
        sgf_content = album["sgf_content"]
        _fail(isinstance(sgf_content, str) and
              hashlib.sha256(sgf_content.encode("utf-8")).hexdigest() == link["production_sgf_sha256"],
              f"album link {link['album_id']} SGF content differs from reviewed preimage")
        for field in ("player_black", "player_white", "event", "date_played", "round_name",
                      "black_rank", "white_rank"):
            _fail(album[field] == link["expected"][field],
                  f"album link {link['album_id']} expected {field} differs from live row")
        if link["slot"] == "selected_event":
            current = _image(conn, KifuAlbumEventSelection.__table__, link["album_id"])
            _fail(current == link["selection_before_image"] and current["event_id"] is None,
                  "selected event complete preimage changed")
            _fail(canonical_sha256(current) == link["selection_before_sha256"],
                  "selected event preimage SHA changed")
            _fail(_raw_scope_sha256(conn, current["selected_raw"], raw_scope_cache, source_batch_cache)
                  == link["raw_scope_sha256"], "selected event raw scope changed")
            continue
        column = {"black": "black_player_id", "white": "white_player_id", "event": "event_id"}[link["slot"]]
        _fail(album[column] == link["expected"]["old_id"],
              f"album link {link['album_id']} expected old ID differs from live row")


def _check_raw_owner(conn, row: dict, link_targets: set[str] | None = None,
                     selected_scope: dict[str, set[int]] | None = None,
                     selected_events: dict[int, set[int]] | None = None,
                     research: dict | None = None) -> None:
    kind = row["owner"]["kind"]
    if "ref" in row["owner"]:
        if kind.startswith("raw_"):
            owner_model = _OWNER[kind][0]
            found = conn.scalar(select(owner_model.id).where(owner_model.raw_value == row["raw_value"]).limit(1))
            _fail(found is None, "new raw ref duplicates an existing raw ID/spelling")
        return
    owner_id = row["owner"]["id"]
    owner_model = _OWNER[kind][0]
    owner_row = conn.execute(select(owner_model.__table__).where(owner_model.id == owner_id)).mappings().one_or_none()
    _fail(owner_row is not None, f"owner ID missing: {kind}:{owner_id}")
    if kind.startswith("raw_"):
        _fail(owner_row["raw_value"] == row["raw_value"],
              f"raw ID {kind}:{owner_id} resolves to different spelling")
        if kind == "raw_event" and row["decision_kind"] == "translated":
            from katrain.web.kifu.raw_event_translation import eligible_raw_title_owner

            _fail(eligible_raw_title_owner(owner_row),
                  "literal raw title needs an approved readable raw owner")
            linked = isinstance(research, dict) and research.get("source_basis") == "linked_sgf_literal_v1"
            if linked:
                direct = conn.execute(text("SELECT id, event_id, duplicate_of_id, list_hidden_reason "
                                           "FROM kifu_albums WHERE event = :raw"),
                                      {"raw": row["raw_value"]}).all()
            else:
                direct = conn.execute(select(KifuAlbum.id, KifuAlbum.event_id,
                                             KifuAlbum.duplicate_of_id, KifuAlbum.list_hidden_reason)
                                      .where(KifuAlbum.event == row["raw_value"])).all()
            review = owner_row["review_metadata"] or {}
            if linked:
                from katrain.core.sgf_parser import SGF
                from katrain.web.kifu.raw_event_translation import sgf_title_ref_matches, SGF_ENGLISH_LINKED_EVENT_PROFILE

                _fail(row.get("generation_rule_version") == "raw-event-title-translation-v1"
                      and review.get("sgf_literal", {}).get("source_basis") == "linked_sgf_literal_v1"
                      and review.get("sgf_literal", {}).get("profile") == SGF_ENGLISH_LINKED_EVENT_PROFILE
                      and review.get("sgf_literal", {}).get("legacy_name_preimages_sha256")
                      == canonical_sha256(research.get("legacy_name_preimages")),
                      "linked raw title needs matching owner approval")
                name_ids = conn.scalars(select(KifuRawEventName.id).where(
                    KifuRawEventName.raw_event_id == owner_id).order_by(KifuRawEventName.id)).all()
                _fail([_image(conn, KifuRawEventName.__table__, name_id) for name_id in name_ids]
                      == research.get("legacy_name_preimages"),
                      "linked raw title complete legacy name set changed")
                expected = research.get("sgf_literal_evidence", {}).get("scope_rows")
                refs = research.get("original_sgf_refs")
                albums = conn.execute(text("SELECT * FROM kifu_albums WHERE event = :raw ORDER BY id"),
                                      {"raw": row["raw_value"]}).mappings().all()
                _fail(isinstance(expected, list) and expected and isinstance(refs, list)
                      and len(albums) == len(expected) == len(refs), "linked raw title physical member set changed")
                ids = [album["id"] for album in albums]
                _fail(ids == [item.get("id") for item in expected] == sorted(set(ids))
                      and len({album["event_id"] for album in albums}) == 1
                      and albums[0]["event_id"] is not None,
                      "linked raw title member IDs or formal series changed")
                _fail(conn.scalar(select(KifuAlbumEventSelection.album_id).where(
                    (KifuAlbumEventSelection.album_id.in_(ids)) |
                    (KifuAlbumEventSelection.selected_raw == row["raw_value"])).limit(1)) is None,
                    "linked raw title gained an event selection")
                for album, frozen, ref in zip(albums, expected, refs):
                    _fail(album["event_id"] == frozen["event_id"]
                          and album["event_edition_id"] == frozen["event_edition_id"]
                          and album["duplicate_of_id"] == frozen["duplicate_of_id"] is None
                          and album["list_hidden_reason"] == frozen["list_hidden_reason"] is None
                          and album["source_path"] == frozen["source_path"]
                          and album["event"] == frozen["event"]
                          and all(album[key] == frozen[key] for key in (
                              "round_name", "date_played", "black_rank", "white_rank")),
                          "linked raw title physical scope changed")
                    content = album["sgf_content"]
                    _fail(isinstance(content, str) and hashlib.sha256(content.encode("utf-8")).hexdigest()
                          == frozen["sgf_sha256"], "linked raw title SGF changed")
                    try:
                        root = SGF.parse_sgf(content)
                        actual_ref = {"album_id": album["id"], "source_path": album["source_path"],
                                      "sgf_sha256": frozen["sgf_sha256"],
                                      "gn_values": root.get_list_property("GN") or [],
                                      "ev_values": root.get_list_property("EV") or []}
                    except Exception as exc:
                        raise BatchError("linked raw title SGF cannot be parsed") from exc
                    _fail(actual_ref == ref and sgf_title_ref_matches(ref, row["raw_value"],
                                                                       SGF_ENGLISH_LINKED_EVENT_PROFILE),
                          "linked raw title EV/GN source differs")
            elif owner_id == _TEAM_OWNER_ID and row["raw_value"] == _TEAM_RAW and review.get("team_scope"):
                team = _team_raw_scope(conn)
                _fail(review["team_scope"] == team["review_scope"]
                      and review["scope_sha256"] == team["review_scope"]["album_scope_sha256"],
                      "team raw title signed album scope changed")
            else:
                _fail(bool(direct) and all(event_id is None and duplicate_id is None and hidden is None
                                           for _, event_id, duplicate_id, hidden in direct),
                      "literal raw title needs only public unlinked direct albums")
            _fail(not (selected_scope or {}).get(row["raw_value"])
                  and conn.scalar(select(KifuAlbumEventSelection.album_id).where(
                      KifuAlbumEventSelection.album_id.in_([album_id for album_id, *_ in direct])).limit(1)) is None,
                  "literal raw title cannot include selected event scope")
        if kind == "raw_event" and (owner_row["category"] == ARCHIVE_DESCRIPTION_CATEGORY
                                    or owner_row["parser_version"] == ARCHIVE_DESCRIPTION_VERSION):
            _fail(row["decision_kind"] == "archive_description"
                  and row["generation_rule_version"] == ARCHIVE_DESCRIPTION_VERSION,
                  "archive owner permits only its dedicated description decision and version")
        if kind == "raw_player":
            raw_in_album = conn.scalar(select(KifuAlbum.id).where(or_(
                KifuAlbum.player_black == row["raw_value"], KifuAlbum.player_white == row["raw_value"])).limit(1))
        else:
            raw_in_album = conn.scalar(select(KifuAlbum.id).where(KifuAlbum.event == row["raw_value"]).limit(1))
        _fail(raw_in_album is not None or (kind == "raw_event" and bool((selected_scope or {}).get(row["raw_value"]))),
              "raw spelling has no live album scope")
    elif kind == "player":
        linked = conn.scalar(select(KifuAlbum.id).where(or_(
            KifuAlbum.black_player_id == owner_id, KifuAlbum.white_player_id == owner_id)).limit(1))
        _fail(linked is not None or _owner_ref(row["owner"]) in (link_targets or set())
              or row.get("generation_rule_version") == "user_authorized_first_pass_v1",
              "player ID is not linked in the current album snapshot or approved links")
    else:
        linked = conn.scalar(select(KifuAlbum.id).where(KifuAlbum.event_id == owner_id).limit(1))
        _fail(linked is not None or bool((selected_events or {}).get(owner_id))
              or row.get("generation_rule_version") == "user_authorized_first_pass_v1"
              or _owner_ref(row["owner"]) in (link_targets or set()),
              "event ID is not linked in the current album snapshot or approved links")


def _affected_albums(conn, candidates: list[dict], links: list[dict] | None = None,
                     selected_scope: dict[str, set[int]] | None = None,
                     selected_events: dict[int, set[int]] | None = None) -> list[int]:
    ids = set()
    for row in candidates:
        owner = row["owner"]
        kind, target = owner["kind"], owner.get("id")
        if kind == "player":
            if target is None:
                continue
            condition = or_(KifuAlbum.black_player_id == target, KifuAlbum.white_player_id == target)
        elif kind == "event":
            if target is None:
                continue
            condition = KifuAlbum.event_id == target
        elif kind == "raw_player":
            condition = or_(KifuAlbum.player_black == row["raw_value"],
                            KifuAlbum.player_white == row["raw_value"])
        else:
            condition = KifuAlbum.event == row["raw_value"]
        ids.update(conn.scalars(select(KifuAlbum.id).where(condition)))
        if kind == "raw_event":
            ids.update((selected_scope or {}).get(row["raw_value"], ()))
        elif kind == "event":
            ids.update((selected_events or {}).get(target, ()))
    ids.update(link["album_id"] for link in links or ())
    return sorted(ids)


def _canonical_shared_permissions(conn, candidates, shared_displays, research_by_hash):
    """Recheck finite canonical collision groups and their exact live sources."""
    from katrain.web.kifu.name_first_pass import canonical_shared_display_candidate

    if not shared_displays:
        return {}
    _fail(all(isinstance(item, dict) and isinstance(item.get("lang"), str)
              and isinstance(item.get("normalized_key"), str)
              and isinstance(item.get("members"), list) for item in shared_displays),
          "shared display permission shape changed")
    url = conn.engine.url
    binding = f"{url.drivername}://{url.host or ''}:{url.port or ''}/{url.database or ''}"
    result = {}
    langs = {item["lang"] for item in shared_displays}
    existing = {
        "player": conn.execute(select(KifuPlayerName.__table__).where(
            KifuPlayerName.lang.in_(langs), KifuPlayerName.status == "verified")).mappings().all(),
        "event": conn.execute(select(KifuEventName.__table__).where(
            KifuEventName.lang.in_(langs), KifuEventName.status == "verified")).mappings().all(),
        "raw_event": conn.execute(select(KifuRawEventName.__table__).where(
            KifuRawEventName.lang.in_(langs), KifuRawEventName.status == "verified")).mappings().all(),
    }
    for permission in shared_displays:
        kind = permission.get("owner_kind", "player")
        _fail(kind in {"player", "event"}, "shared display owner kind changed")
        key = (kind, permission["lang"], permission["normalized_key"])
        _fail(key not in result and permission.get("database_binding") == binding,
              "shared display database binding or group changed")
        rows = [row for row in candidates if row.get("owner", {}).get("kind") == kind
                and row.get("lang") == key[1] and normalize_alias(row.get("display_name", "")) == key[2]]
        _fail(bool(rows) and all(canonical_shared_display_candidate(
            row, (research_by_hash or {}).get(row.get("research_sha256")), permission) for row in rows),
            "shared display candidate or source permission changed")
        members = {member["id"]: member["source_preimage_sha256"] for member in permission["members"]}
        observed = {row[f"{kind}_id"] for row in existing[kind]
                    if row["lang"] == key[1] and normalize_alias(row["display_name"]) == key[2]}
        observed.update(row["owner"]["id"] for row in rows)
        _fail(observed == set(members), "shared display collision members changed")
        for owner_id, source_hash in members.items():
            owner = _image(conn, (KifuPlayer if kind == "player" else KifuEvent).__table__, owner_id)
            _fail(owner is not None and canonical_sha256(owner) == source_hash,
                  "shared display source owner changed")
        raw_members = {member["id"]: member["source_preimage_sha256"]
                       for member in permission.get("raw_members", ())}
        observed_raw = {row["raw_event_id"] for row in existing["raw_event"]
                        if row["lang"] == key[1] and normalize_alias(row["display_name"]) == key[2]}
        if kind == "event":
            _fail(observed_raw == set(raw_members), "shared display raw-event members changed")
            for owner_id, source_hash in raw_members.items():
                owner = _image(conn, KifuRawEventValue.__table__, owner_id)
                _fail(owner is not None and canonical_sha256(owner) == source_hash,
                      "shared display raw-event source changed")
        else:
            _fail(not raw_members, "player shared display cannot name raw events")
        result[key] = (set(members), set(raw_members))
    return result


def _check_cross_bundle_collisions(conn, candidates: list[dict], *, owners=(), research_by_hash=None,
                                   resolved_refs=None, shared_displays=()) -> None:
    from katrain.web.kifu import name_first_pass
    from katrain.web.kifu.identity import _approved_raw_event_names, _approved_raw_player_names
    from katrain.web.kifu.raw_event_translation import (
        VERSION as RAW_TITLE_VERSION, eligible_literal_raw_name, eligible_raw_title_owner,
    )
    languages = {
        row["lang"]
        for row in candidates
        if row["decision_kind"] in {"conventional", "generated", "corrected", "composed", "transliterated", "translated"}
    }
    if not languages:
        return
    canonical_shared = _canonical_shared_permissions(conn, candidates, shared_displays, research_by_hash)
    existing_names = defaultdict(list)
    for kind, (_owner_model, name_model, owner_column) in _OWNER.items():
        names = conn.execute(select(name_model.__table__).where(name_model.lang.in_(languages),
                                                                 name_model.status == "verified")).mappings()
        for existing in names:
            existing_names[(existing["lang"], normalize_alias(existing["display_name"]))].append(
                (kind, existing[owner_column], existing["evidence_id"], dict(existing)))
    declarations = {_owner_ref(item["owner"]): item for item in owners}
    qualified_raw = {}
    event_keys = {(row["lang"], normalize_alias(row["display_name"])) for row in candidates
                  if row["decision_kind"] in {"conventional", "generated", "corrected", "composed",
                                              "transliterated", "translated"}
                  and row["owner"]["kind"] in {"event", "raw_event"}}
    existing_raw_event_ids = {item[3]["id"] for key in event_keys for item in existing_names[key]
                              if item[0] == "raw_event"}
    qualified_raw_events = set()
    if existing_raw_event_ids:
        with Session(bind=conn) as db:
            qualified_raw_events = {
                name.id for name, _raw, proof in _approved_raw_event_names(db, name_ids=existing_raw_event_ids)
                if (isinstance(proof, dict) and not proof.get("record_label")
                    and (proof.get("first_pass") or proof.get("linked_literal")))
                or (proof is None and name.decision_kind == "translated"
                    and name.generation_rule_version == RAW_TITLE_VERSION)
            }
    for row in candidates:
        if row["decision_kind"] not in {"conventional", "generated", "corrected", "composed", "transliterated", "translated"}:
            continue
        owner = row["owner"]
        own_kind, own_id = owner["kind"], owner.get("id")
        if "ref" in owner and resolved_refs is not None:
            own_id = resolved_refs.get(_owner_ref(owner))
            _fail(type(own_id) is int and own_id > 0, "applied symbolic owner resolution is missing")
        name_key = normalize_alias(row["display_name"])
        incoming_literal_raw = (
            own_kind == "raw_event" and row["decision_kind"] == "translated"
            and row["generation_rule_version"] == RAW_TITLE_VERSION
            and row.get("translation_method") == "literal_event_title"
            and row["review_status"] == "approved" and "id" in owner
            and eligible_raw_title_owner(_image(conn, KifuRawEventValue.__table__, own_id) or {})
        )
        for kind, existing_id, evidence_id, existing_name in existing_names[(row["lang"], name_key)]:
            if kind == own_kind and existing_id == own_id:
                continue
            canonical_ids, raw_event_ids = canonical_shared.get(
                (own_kind, row["lang"], name_key), (set(), set()))
            if (own_kind == kind and own_kind in {"player", "event"}
                    and {own_id, existing_id} <= canonical_ids):
                continue
            if own_kind == "event" and kind == "raw_event" and own_id in canonical_ids \
                    and existing_id in raw_event_ids:
                continue
            incoming_shared = (own_kind == "raw_player" and name_first_pass.shared_display_candidate(
                row, declarations.get(_owner_ref(owner), {}).get("raw_display_scope")))
            incoming_event_shared = (own_kind == "raw_event" and name_first_pass.shared_event_display_candidate(
                row, (research_by_hash or {}).get(row.get("research_sha256"))))
            if kind == "raw_player" and (own_kind == "raw_player" or own_kind == "player"):
                cache_key = (row["lang"], name_key)
                if cache_key not in qualified_raw:
                    raw_ids = {item[1] for item in existing_names[cache_key] if item[0] == "raw_player"}
                    values = {image["raw_value"] for raw_id in raw_ids
                              if (image := _image(conn, KifuRawPlayerValue.__table__, raw_id))}
                    with Session(bind=conn) as db:
                        qualified_raw[cache_key] = {
                            name.id for name, _raw, scope in _approved_raw_player_names(
                                db, values=values, lang=row["lang"])
                            if name.generation_rule_version == name_first_pass.VERSION
                            and scope is not None and normalize_alias(name.display_name) == name_key
                        }
            existing_shared = kind == "raw_player" and existing_name["id"] in qualified_raw.get(
                (row["lang"], name_key), set())
            if (incoming_shared and kind == "player") or (existing_shared and own_kind == "player") or (
                    incoming_shared and existing_shared and own_kind == kind == "raw_player"):
                continue
            existing_event_shared = kind == "raw_event" and existing_name["id"] in qualified_raw_events
            if ((incoming_event_shared and kind == "event")
                    or (existing_event_shared and own_kind == "event")
                    or (incoming_event_shared and existing_event_shared and own_kind == kind == "raw_event")):
                continue
            _fail(row.get("generation_rule_version") != "user_authorized_first_pass_v1",
                  f"first-pass normalized name collision: {row['lang']}:{name_key}")
            _fail(row.get("generation_rule_version") != "nikl-zh-ko-personal-name-v1",
                  f"Chinese generated name collides with another owner: {row['lang']}:{name_key}")
            evidence = _image(conn, KifuNameResearchEvidence.__table__, evidence_id) if evidence_id else None
            if incoming_literal_raw and kind == "event":
                continue
            payload = (evidence or {}).get("research_payload") or {}
            prior_research = payload.get("research") if isinstance(payload, dict) else None
            prior_linked = (isinstance(prior_research, dict)
                            and prior_research.get("source_basis") == "linked_sgf_literal_v1")
            linked_series = (
                own_kind == "event" and type(own_id) is int
                and isinstance(prior_research.get("sgf_literal_evidence"), dict)
                and isinstance(prior_research["sgf_literal_evidence"].get("scope_rows"), list)
                and bool(prior_research["sgf_literal_evidence"]["scope_rows"])
                and all(scope.get("event_id") == own_id for scope in
                        prior_research["sgf_literal_evidence"]["scope_rows"])
            ) if prior_linked else False
            if (kind == "raw_event" and (incoming_literal_raw or own_kind == "event")
                    and eligible_literal_raw_name(existing_name, evidence or {},
                                                  _image(conn, KifuRawEventValue.__table__, existing_id) or {},
                                                  allow_linked=linked_series)
                    and (not prior_linked or linked_series)):
                continue
            previous = payload
            previous_candidate = previous.get("candidate", {}) if isinstance(previous, dict) else {}
            _fail(
                row["decision_kind"] not in {"composed", "transliterated"}
                and row.get("generation_rule_version") != "primary-orthographic-v1"
                and previous_candidate.get("decision_kind") not in {"composed", "transliterated"}
                and previous_candidate.get("generation_rule_version") != "primary-orthographic-v1"
                and row.get("collision_decision") == "distinct_people_confirmed"
                and row.get("collision_basis")
                and previous_candidate.get("collision_decision") == "distinct_people_confirmed"
                and previous_candidate.get("collision_basis"),
                f"cross-bundle normalized name collision: {row['lang']}:{name_key}",
            )


def _inspect(
    conn, bundle: dict, registry: dict, inventory: dict, evidence_records: list[dict], *, approved_snapshot=None,
    prior_proofs: dict | None = None,
) -> dict:
    if (
        bundle.get("transliteration") is not None or bundle.get("primary_orthographic") is not None
    ) and approved_snapshot is None:
        approved_snapshot = _approved_name_snapshot(conn)
    report = _prevalidate(bundle, registry, inventory, evidence_records, approved_snapshot=approved_snapshot)
    selected_scope, selected_events = _check_snapshot(conn, inventory)
    _check_catalog(conn, bundle)
    if bundle.get("primary_orthographic") is not None:
        aliases = orthographic_alias_snapshot(conn)
        for signed in bundle["primary_orthographic"]["batches"]:
            _fail(signed["content"]["known_aliases"] == aliases, "orthographic known alias snapshot changed")
    if bundle["bundle_format"] in {2, 3, 4}:
        _check_owner_manifest(conn, bundle)
        _check_album_links(conn, bundle)
    _check_name_preimages(conn, bundle["candidates"], registry, prior_proofs)
    if bundle.get("primary_orthographic") is not None or any(
        row.get("source_basis") == "normative_zh_ko_v1" for row in evidence_records
    ):
        _check_verified_sources(conn, evidence_records)
    link_targets = {_owner_ref(link["target"]) for link in bundle.get("album_links", ())}
    research_by_hash = {canonical_sha256(record): record for record in evidence_records}
    _check_first_pass_sources(conn, bundle["candidates"], research_by_hash, bundle.get("owners", []))
    for candidate in bundle["candidates"]:
        _check_raw_owner(conn, candidate, link_targets, selected_scope, selected_events,
                         research_by_hash.get(candidate.get("research_sha256")))
    _check_cross_bundle_collisions(conn, bundle["candidates"], owners=bundle.get("owners", ()),
                                   research_by_hash=research_by_hash,
                                   shared_displays=bundle.get("shared_displays", ()))
    return {**report, "bundle_sha256": canonical_sha256(bundle),
            "affected_albums": _affected_albums(conn, bundle["candidates"], bundle.get("album_links"),
                                                 selected_scope, selected_events),
            "estimated_undo_rows": len(bundle["candidates"]) * 2
            + len(bundle.get("album_links", ())) + sum("ref" in owner["owner"] for owner in bundle.get("owners", ()))}


def _check_bundle_hash(bundle, expected_bundle_sha256):
    if bundle.get("bundle_format") == 4 or expected_bundle_sha256 is not None:
        _fail(isinstance(expected_bundle_sha256, str) and _SHA256.fullmatch(expected_bundle_sha256) is not None,
              "trusted external bundle SHA-256 is required")
        _fail(canonical_sha256(bundle) == expected_bundle_sha256, "trusted bundle SHA-256 mismatch")


def dry_run_bundle(engine, bundle: dict, registry: dict, inventory: dict, evidence_records: list[dict],
                   *, expected_bundle_sha256: str | None = None) -> dict:
    """Validate against the live database without issuing any write statement."""
    _check_bundle_hash(bundle, expected_bundle_sha256)
    with engine.connect() as conn:
        return _inspect(conn, bundle, registry, inventory, evidence_records)


def _composition_evidence(conn, row: dict, composition: dict, resolved: dict[str, int]) -> dict:
    """Bind immutable approvals to the same-language base just written under this lock."""
    _fail(row["owner"]["kind"] == "raw_event", "composed names require raw event owners")
    series_id = resolved[_owner_ref(row["series_owner"])]
    base = conn.execute(select(KifuEventName.__table__).where(
        KifuEventName.event_id == series_id, KifuEventName.lang == row["lang"])).mappings().one_or_none()
    _fail(base is not None and base["status"] == "verified", "composed base name is missing or unapproved")
    evidence = _image(conn, KifuNameResearchEvidence.__table__, base["evidence_id"])
    candidate = ((evidence or {}).get("research_payload") or {}).get("candidate")
    _fail(evidence is not None and evidence["review_status"] == "approved"
          and evidence["event_id"] == series_id and evidence["lang"] == row["lang"]
          and evidence["revision"] == base["revision"]
          and evidence["candidate_name"] == base["display_name"]
          and isinstance(candidate, dict) and base_candidate_sha256(candidate) == row["base_candidate_sha256"],
          "composed base evidence differs from approved dependency")
    rule = next(rule for rule in composition["rules"] if rule["content"]["lang"] == row["lang"])
    return {
        "version": composition["version"], "rule": rule, "scope": composition["scope"],
        "dependencies": {
            "series_event_id": series_id, "base_name_id": base["id"],
            "base_evidence_id": base["evidence_id"], "base_revision": base["revision"],
            "base_candidate_sha256": row["base_candidate_sha256"],
            "composition_rule_sha256": row["composition_rule_sha256"],
            "raw_scope_sha256": row["raw_scope_sha256"],
            "scope_sha256": canonical_sha256(composition["scope"]),
        },
    }


def _candidate_evidence(
    row: dict,
    research_by_hash: dict[str, dict],
    registry_id: int,
    revision: int,
    owner_id: int,
    composition: dict | None = None,
    transliteration: dict | None = None,
    raw_display_scope: dict | None = None,
    archive_description: dict | None = None,
    primary_orthographic: dict | None = None,
    normative_ja_ko: dict | None = None,
    normative_zh_ko: dict | None = None,
    first_pass: dict | None = None,
) -> dict:
    owner = row["owner"]
    produced_at = datetime.fromisoformat(row["produced_at"].replace("Z", "+00:00"))
    reviewed_at = datetime.fromisoformat(row["reviewed_at"].replace("Z", "+00:00"))
    payload = {"candidate": row, "research": research_by_hash.get(row.get("research_sha256"))}
    if normative_ja_ko is not None:
        payload["normative_ja_ko"] = normative_ja_ko
    if normative_zh_ko is not None:
        payload["normative_zh_ko"] = normative_zh_ko
    if first_pass is not None:
        payload["first_pass"] = first_pass
    if primary_orthographic is not None:
        payload["primary_orthographic"] = primary_orthographic
    if composition is not None:
        payload["composition"] = composition
    if transliteration is not None:
        payload["transliteration"] = transliteration
    if raw_display_scope is not None:
        payload["raw_display_scope"] = raw_display_scope
    if archive_description is not None:
        payload["archive_description"] = archive_description
    return {
        _OWNER_EVIDENCE_COLUMN[owner["kind"]]: owner_id, "lang": row["lang"], "revision": revision,
        "source_registry_id": registry_id, "candidate_name": row["display_name"],
        "decision_kind": row["decision_kind"], "generation_rule_version": row["generation_rule_version"],
        "research_payload": payload,
        "producer_id": row["producer_id"], "producer_model": row["producer_model"],
        "produced_at": produced_at, "reviewer_id": row["reviewer_id"],
        "reviewer_model": row["reviewer_model"], "reviewed_at": reviewed_at,
        "review_status": "approved",
    }


def _apply_candidate(conn, row: dict, research_by_hash: dict[str, dict], registry_id: int,
                     batch_id: int, sequence: int, resolved: dict[str, int] | None = None,
                     composition: dict | None = None, raw_display_scope: dict | None = None,
                     archive_description: dict | None = None, registry: dict | None = None,
                     prior_proofs: dict | None = None) -> int:
    owner = row["owner"]
    owner_id = resolved[_owner_ref(owner)] if resolved is not None else owner["id"]
    _owner_model, name_model, owner_column = _OWNER[owner["kind"]]
    name_table = name_model.__table__
    current = conn.execute(select(name_table).where(name_table.c[owner_column] == owner_id,
                                                    name_table.c.lang == row["lang"])).mappings().one_or_none()
    if "first_pass_correction" in row:
        _check_first_pass_correction(conn, row, registry, prior_proofs)
    if row.get("generation_rule_version") == "user_authorized_first_pass_v1":
        _fail("first_pass_correction" in row or current is None
              or current["status"] != "verified" and current["evidence_id"] is None,
              "first pass cannot replace verified or evidence-backed name")
    before = _image(conn, name_table, current["id"]) if current else None
    revision = max(int(current["revision"] or 0), 0) + 1 if current else 1
    evidence_table = KifuNameResearchEvidence.__table__
    latest = conn.scalar(select(func.max(evidence_table.c.revision)).where(
        evidence_table.c[_OWNER_EVIDENCE_COLUMN[owner["kind"]]] == owner_id,
        evidence_table.c.lang == row["lang"]))
    revision = max(revision, int(latest or 0) + 1)
    composed = _composition_evidence(conn, row, composition, resolved) if row["decision_kind"] == "composed" else None
    transliteration = (
        {"batch_id": batch_id, "source_anchor": research_by_hash[row["source_anchor_sha256"]]}
        if row["decision_kind"] == "transliterated"
        else None
    )
    evidence_id, evidence_after = _insert(
        conn,
        KifuNameResearchEvidence,
        _candidate_evidence(
            row,
            research_by_hash,
            registry_id,
            revision,
            owner_id,
            composed,
            transliteration,
            (
                {"batch_id": batch_id, "scope_sha256": canonical_sha256(raw_display_scope)}
                if raw_display_scope is not None
                else None
            ),
            archive_description,
            (
                {"batch_id": batch_id, "source_anchor": research_by_hash[row["source_anchor_sha256"]]}
                if row.get("generation_rule_version") == "primary-orthographic-v1"
                else None
            ),
            ({"batch_id": batch_id, "research_sha256": row["research_sha256"],
              "candidate_sha256": canonical_sha256(row)}
             if row.get("generation_rule_version") == "nikl-ja-ko-personal-name-v1" else None),
            ({"batch_id": batch_id, "research_sha256": row["research_sha256"],
              "candidate_sha256": canonical_sha256(row)}
             if row.get("generation_rule_version") == "nikl-zh-ko-personal-name-v1" else None),
            first_pass=({"batch_id": batch_id, "research_sha256": row["research_sha256"],
                         "candidate_sha256": canonical_sha256(row),
                         "verification_level": "generated_first_pass",
                         "raw_scope_sha256": canonical_sha256(research_by_hash[row["research_sha256"]]["raw_scope"])
                         if row["owner"]["kind"] == "raw_event" else
                         research_by_hash[row["research_sha256"]].get("raw_display_scope_sha256")
                         if row["owner"]["kind"] == "raw_player" else None}
                        if row.get("generation_rule_version") == "user_authorized_first_pass_v1" else None),
        ),
    )
    _record_change(conn, batch_id, sequence, KifuNameResearchEvidence, evidence_id, None, evidence_after)
    sequence += 1
    desired = {"display_name": row["display_name"], "status": "verified",
               "decision_kind": row["decision_kind"], "generation_rule_version": row["generation_rule_version"],
               "revision": revision, "evidence_id": evidence_id}
    if owner["kind"] in {"player", "event"}:
        desired["verified_at"] = datetime.fromisoformat(row["reviewed_at"].replace("Z", "+00:00"))
    if current:
        conn.execute(name_table.update().where(name_table.c.id == current["id"]).values(**desired))
        name_id = current["id"]
    else:
        inserted = {owner_column: owner_id, "lang": row["lang"], **desired}
        name_id, _ = _insert(conn, name_model, inserted)
    after = _image(conn, name_table, name_id)
    _record_change(conn, batch_id, sequence, name_model, name_id, before, after)
    return sequence + 1


def _apply_owners(conn, bundle: dict, batch_id: int, sequence: int) -> tuple[dict[str, int], int]:
    resolved = {}
    for declaration in bundle.get("owners", ()):
        owner = declaration["owner"]
        token = _owner_ref(owner)
        if "id" in owner:
            resolved[token] = owner["id"]
            continue
        model = _OWNER[owner["kind"]][0]
        created = dict(declaration["create"])
        if owner["kind"].startswith("raw_"):
            created["review_status"] = "approved"
            created["review_metadata"] = declaration["category_review"]
        row_id, after = _insert(conn, model, created)
        _record_change(conn, batch_id, sequence, model, row_id, None, after)
        sequence += 1
        resolved[token] = row_id
    return resolved, sequence


def _apply_links(conn, bundle: dict, batch_id: int, sequence: int, resolved: dict[str, int]) -> int:
    table = KifuAlbumEventSelection.__table__ if bundle["bundle_format"] == 4 else KifuAlbum.__table__
    model = KifuAlbumEventSelection if bundle["bundle_format"] == 4 else KifuAlbum
    grouped = defaultdict(list)
    for link in bundle.get("album_links", ()):
        grouped[link["album_id"]].append(link)
    for row_id, links in sorted(grouped.items()):
        before = _image(conn, table, row_id)
        changes = {}
        if bundle["bundle_format"] == 4:
            _fail(before == links[0]["selection_before_image"], "selected event complete preimage changed")
        for link in links:
            column = {"black": "black_player_id", "white": "white_player_id", "event": "event_id", "selected_event": "event_id"}[link["slot"]]
            target_id = resolved[_owner_ref(link["target"])]
            _fail(before[column] == link["expected"]["old_id"], "album link changed after snapshot check")
            if before[column] != target_id:
                changes[column] = target_id
        if not changes:
            continue
        conn.execute(table.update().where(_primary_key(table) == row_id).values(**changes))
        after = _image(conn, table, row_id)
        _record_change(conn, batch_id, sequence, model, row_id, before, after)
        sequence += 1
    return sequence


def _check_applied_v4(conn, batch, bundle):
    from katrain.web.kifu.event_selection import verified_selection_rows

    _fail(batch["reviewed_artifact"].get("bundle") == bundle, "applied bundle artifact changed")
    changes = conn.execute(select(KifuNameChange.__table__).where(
        KifuNameChange.batch_id == batch["id"])).mappings().all()
    resolved = batch["reviewed_artifact"].get("resolved_refs", {})
    expected_targets = {(KifuAlbumEventSelection.__tablename__, link["album_id"])
                        for link in bundle["album_links"]}
    for declaration in bundle["owners"]:
        owner = declaration["owner"]
        model = _OWNER[owner["kind"]][0]
        owner_id = resolved.get(_owner_ref(owner))
        _fail(type(owner_id) is int and owner_id > 0, "applied batch owner resolution is missing")
        if "id" in owner:
            _fail(owner_id == owner["id"], "applied batch existing owner resolution changed")
            live_owner = _image(conn, model.__table__, owner_id)
            _fail(live_owner is not None and all(
                live_owner.get(key) == value for key, value in declaration["preimage"].items()),
                "applied batch existing owner preimage changed")
        else:
            expected_targets.add((model.__tablename__, owner_id))
    changes_by_target = {(change["target_table"], change["target_row_id"]): change for change in changes}
    for candidate in bundle["candidates"]:
        owner = candidate["owner"]
        _owner_model, name_model, owner_column = _OWNER[owner["kind"]]
        owner_id = resolved.get(_owner_ref(owner))
        name = conn.execute(select(name_model.__table__).where(
            name_model.__table__.c[owner_column] == owner_id,
            name_model.lang == candidate["lang"])).mappings().one_or_none()
        _fail(name is not None, "applied batch name after-image missing")
        expected_targets.add((name_model.__tablename__, name["id"]))
        expected_targets.add((KifuNameResearchEvidence.__tablename__, name["evidence_id"]))
        name_change = changes_by_target.get((name_model.__tablename__, name["id"]))
        preimage = candidate.get("name_preimage_sha256")
        _fail(name_change is not None and preimage == (
            canonical_sha256(name_change["before_image"]) if name_change["before_image"] is not None else None),
            "applied batch name preimage differs from signed candidate")
        _fail(name["status"] == "verified" and name["display_name"] == candidate["display_name"]
              and name["decision_kind"] == candidate["decision_kind"]
              and name["generation_rule_version"] == candidate["generation_rule_version"],
              "applied batch name differs from signed candidate")
        evidence = conn.execute(select(KifuNameResearchEvidence.__table__).where(
            KifuNameResearchEvidence.id == name["evidence_id"])).mappings().one_or_none()
        _fail(evidence is not None and evidence["revision"] == name["revision"],
              "applied batch candidate evidence missing or revised")
        evidence_change = changes_by_target.get((KifuNameResearchEvidence.__tablename__, name["evidence_id"]))
        _fail(evidence_change is not None and evidence_change["before_image"] is None,
              "applied batch evidence creation ledger changed")
        payload = evidence["research_payload"]
        _fail(isinstance(payload, dict) and payload.get("candidate") == candidate,
              "applied batch evidence differs from signed candidate")
        research = payload.get("research")
        research_hash = candidate.get("research_sha256")
        _fail((canonical_sha256(research) == research_hash) if research_hash else research is None,
              "applied batch research differs from signed candidate")
        transliteration = None
        if candidate["decision_kind"] == "transliterated":
            proof = payload.get("transliteration")
            _fail(
                isinstance(proof, dict)
                and proof.get("batch_id") == batch["id"]
                and canonical_sha256(proof.get("source_anchor")) == candidate["source_anchor_sha256"],
                "applied transliteration source proof changed",
            )
            transliteration = {"batch_id": batch["id"], "source_anchor": proof["source_anchor"]}
        expected_evidence = _candidate_evidence(
            candidate,
            {research_hash: research} if research_hash else {},
            batch["source_registry_id"],
            name["revision"],
            owner_id,
            (
                _composition_evidence(conn, candidate, bundle["composition"], resolved)
                if candidate["decision_kind"] == "composed"
                else None
            ),
            transliteration,
            ({"batch_id": batch["id"], "scope_sha256": candidate["raw_display_scope_sha256"]}
             if "raw_display_scope_sha256" in candidate else None),
            normative_ja_ko=({"batch_id": batch["id"], "research_sha256": research_hash,
                              "candidate_sha256": canonical_sha256(candidate)}
                             if candidate.get("generation_rule_version") == "nikl-ja-ko-personal-name-v1" else None),
            normative_zh_ko=({"batch_id": batch["id"], "research_sha256": research_hash,
                              "candidate_sha256": canonical_sha256(candidate)}
                             if candidate.get("generation_rule_version") == "nikl-zh-ko-personal-name-v1" else None),
            first_pass=({"batch_id": batch["id"], "research_sha256": research_hash,
                         "candidate_sha256": canonical_sha256(candidate),
                         "verification_level": "generated_first_pass",
                         "raw_scope_sha256": canonical_sha256(research["raw_scope"])
                         if candidate["owner"]["kind"] == "raw_event" else
                         research.get("raw_display_scope_sha256")
                         if candidate["owner"]["kind"] == "raw_player" else None}
                        if candidate.get("generation_rule_version") == "user_authorized_first_pass_v1" else None),
        )
        for key, value in expected_evidence.items():
            stored = evidence[key]
            if isinstance(value, datetime) and isinstance(stored, datetime) and stored.tzinfo is None:
                value = value.replace(tzinfo=None)
            _fail(stored == value, "applied batch evidence differs from signed candidate")
    actual_targets = {(change["target_table"], change["target_row_id"]) for change in changes}
    _fail(actual_targets == expected_targets and len(changes) == len(expected_targets),
          "applied batch full ledger changed")
    for change in changes:
        table = _UNDO_TABLES.get(change["target_table"])
        _fail(table is not None and _image(conn, table, change["target_row_id"]) == change["after_image"],
              "applied batch current after-image changed")
    table = KifuAlbumEventSelection.__table__
    ids = [link["album_id"] for link in bundle["album_links"]]
    selections = conn.execute(select(table).where(table.c.album_id.in_(ids))).mappings().all()
    proofs = verified_selection_rows(conn, selections)
    _fail(all(proofs.get(album_id, {}).get("name_batch_id") == batch["id"] for album_id in ids),
          "applied selection target or ledger proof changed")

def apply_bundle(engine, bundle: dict, registry: dict, inventory: dict, evidence_records: list[dict],
                 *, expected_bundle_sha256: str | None = None) -> dict:
    """Apply exactly one reviewed finite bundle in one locked transaction."""
    _check_bundle_hash(bundle, expected_bundle_sha256)
    bundle_hash = canonical_sha256(bundle)
    has_transliteration = bundle.get("transliteration") is not None or bundle.get("primary_orthographic") is not None
    has_positive = any(row.get("generation_rule_version") in {
        "nikl-ja-ko-personal-name-v1", "nikl-zh-ko-personal-name-v1"}
                       for row in bundle["candidates"])
    has_first_pass = any(row.get("generation_rule_version") == "user_authorized_first_pass_v1"
                         for row in bundle["candidates"])
    normative_research = [record for record in evidence_records
                          if record.get("source_basis") in {"normative_ja_ko_v1", "normative_zh_ko_v1"}]
    with _locked_write(engine, search_operation=("name_apply", {"bundle_sha256": bundle_hash})) as conn:
        previous = conn.execute(select(KifuNameBatch).where(KifuNameBatch.bundle_sha256 == bundle_hash)).mappings().one_or_none()
        if previous is not None:
            _fail(previous["status"] == "applied", "bundle was previously undone; issue a new reviewed revision")
            if has_transliteration or has_positive:
                _prevalidate(
                    bundle,
                    registry,
                    inventory,
                    evidence_records,
                    approved_snapshot=previous["reviewed_artifact"].get("approved_name_snapshot"),
                )
                _fail(
                    previous["reviewed_artifact"].get("bundle") == bundle
                    and previous["reviewed_artifact"].get("research_hashes")
                    == sorted(canonical_sha256(record) for record in evidence_records),
                    "applied transliteration artifact changed",
                )
                if has_positive:
                    _fail(previous["reviewed_artifact"].get("normative_research") == normative_research,
                          "applied positive generation research changed")
                changes = (
                    conn.execute(select(KifuNameChange).where(KifuNameChange.batch_id == previous["id"]))
                    .mappings()
                    .all()
                )
                _fail(
                    changes
                    and all(
                        _image(conn, _UNDO_TABLES[change["target_table"]], change["target_row_id"])
                        == change["after_image"]
                        for change in changes
                    ),
                    "applied transliteration after-image changed",
                )
                _check_cross_bundle_collisions(
                    conn, bundle["candidates"], owners=bundle.get("owners", ()),
                    research_by_hash={canonical_sha256(item): item for item in evidence_records},
                    resolved_refs=previous["reviewed_artifact"].get("resolved_refs", {}),
                    shared_displays=bundle.get("shared_displays", ()),
                )
                if bundle.get("primary_orthographic") is not None or any(
                    row.get("source_basis") == "normative_zh_ko_v1" for row in evidence_records
                ):
                    _check_verified_sources(conn, evidence_records)
            if has_first_pass:
                _prevalidate(bundle, registry, inventory, evidence_records)
                _fail(previous["reviewed_artifact"].get("research_hashes") ==
                      sorted(canonical_sha256(record) for record in evidence_records),
                      "applied first-pass research changed")
                _check_first_pass_sources(conn, bundle["candidates"],
                                          {canonical_sha256(record): record for record in evidence_records},
                                          bundle.get("owners", []))
            if bundle["bundle_format"] == 4 or has_first_pass:
                _prevalidate(
                    bundle,
                    registry,
                    inventory,
                    evidence_records,
                    approved_snapshot=previous["reviewed_artifact"].get("approved_name_snapshot"),
                )
                _check_applied_v4(conn, previous, bundle)
            return {"status": "already_applied", "batch_id": previous["id"], "change_count": 0}
        approved_snapshot = _approved_name_snapshot(conn) if has_transliteration else None
        prior_proofs = {}
        report = _inspect(conn, bundle, registry, inventory, evidence_records,
                          approved_snapshot=approved_snapshot, prior_proofs=prior_proofs)
        registry_id, _registry_after = _source_registry_for_batch(conn, registry, bundle)
        batch_id, _ = _insert(
            conn,
            KifuNameBatch,
            {
                "bundle_sha256": bundle_hash,
                "inventory_sha256": inventory["sha256"],
                "source_registry_id": registry_id,
                "reviewed_artifact": {
                    "bundle": bundle,
                    "research_hashes": sorted(canonical_sha256(item) for item in evidence_records),
                    **({"normative_research": normative_research} if has_positive else {}),
                    **({"approved_name_snapshot": approved_snapshot} if has_transliteration else {}),
                    **(
                        {
                            "orthographic_anchors": [
                                item for item in evidence_records if item.get("evidence_kind") == "primary_orthographic"
                            ],
                            "orthographic_anchor_hashes": sorted(
                                canonical_sha256(item)
                                for item in evidence_records
                                if item.get("evidence_kind") == "primary_orthographic"
                            ),
                        }
                        if bundle.get("primary_orthographic") is not None
                        else {}
                    ),
                },
                "status": "pending",
            },
        )
        sequence = 1
        # Keep the immutable registry snapshot because the retained audit batch references it.
        resolved, sequence = _apply_owners(conn, bundle, batch_id, sequence)
        if bundle["bundle_format"] != 4:
            sequence = _apply_links(conn, bundle, batch_id, sequence, resolved)
        research_by_hash = {canonical_sha256(item): item for item in evidence_records}
        for candidate in sorted(bundle["candidates"], key=lambda row: row["decision_kind"] == "composed"):
            raw_scope = next((declaration.get("raw_display_scope") for declaration in bundle.get("owners", ())
                              if declaration["owner"] == candidate["owner"]), None)
            archive = (archive_description_scope(bundle["inventory_sha256"], next(
                declaration for declaration in bundle["owners"] if declaration["owner"] == candidate["owner"]))
                if candidate["decision_kind"] == "archive_description" else None)
            sequence = _apply_candidate(conn, candidate, research_by_hash, registry_id, batch_id, sequence,
                                        resolved if bundle["bundle_format"] in {2, 3, 4} else None,
                                        bundle.get("composition"), raw_scope, archive, registry, prior_proofs)
        if bundle["bundle_format"] == 4:
            sequence = _apply_links(conn, bundle, batch_id, sequence, resolved)
        if bundle["bundle_format"] in {2, 3, 4}:
            artifact = {
                "bundle": bundle,
                "research_hashes": sorted(canonical_sha256(item) for item in evidence_records),
                **({"normative_research": normative_research} if has_positive else {}),
                "resolved_refs": resolved,
                **({"approved_name_snapshot": approved_snapshot} if has_transliteration else {}),
                **(
                    {
                        "orthographic_anchors": [
                            item for item in evidence_records if item.get("evidence_kind") == "primary_orthographic"
                        ],
                        "orthographic_anchor_hashes": sorted(
                            canonical_sha256(item)
                            for item in evidence_records
                            if item.get("evidence_kind") == "primary_orthographic"
                        ),
                    }
                    if bundle.get("primary_orthographic") is not None
                    else {}
                ),
            }
            conn.execute(
                KifuNameBatch.__table__.update().where(KifuNameBatch.id == batch_id).values(reviewed_artifact=artifact)
            )
        conn.execute(
            KifuNameBatch.__table__.update()
            .where(KifuNameBatch.id == batch_id)
            .values(status="applied", applied_at=datetime.now(timezone.utc))
        )
        return {"status": "applied", "batch_id": batch_id, "change_count": sequence - 1,
                "affected_albums": report["affected_albums"], "resolved_refs": resolved}


def _source_registry_for_batch(conn, registry: dict, bundle: dict) -> tuple[int, dict | None]:
    """Insert pinned registry if needed; the batch row preserves it for later audit."""
    table = KifuNameSourceRegistry.__table__
    found = conn.execute(select(table).where(table.c.version == registry["version"],
                                             table.c.sha256 == bundle["registry_sha256"])).mappings().one_or_none()
    if found:
        _fail(found["registry"] == registry, "stored registry contents differ from pinned registry")
        return found["id"], None
    return _insert(conn, KifuNameSourceRegistry, {"version": registry["version"],
                                                 "sha256": bundle["registry_sha256"], "registry": registry})


def batch_status(engine, batch_id: int) -> dict:
    with engine.connect() as conn:
        row = conn.execute(select(KifuNameBatch).where(KifuNameBatch.id == batch_id)).mappings().one_or_none()
        _fail(row is not None, f"batch {batch_id} not found")
        count = conn.scalar(select(func.count()).select_from(KifuNameChange)
                            .where(KifuNameChange.batch_id == batch_id))
        return {"batch_id": batch_id, "status": row["status"], "bundle_sha256": row["bundle_sha256"],
                "inventory_sha256": row["inventory_sha256"], "change_count": count}


def _retained_composition_dependency(conn, table, row_id: int, before_image: dict | None) -> bool:
    """Block undo only when its restored image would break a retained JSON dependency."""
    key = {KifuEventName.__tablename__: "base_name_id",
           KifuNameResearchEvidence.__tablename__: "base_evidence_id"}.get(table.name)
    if key is None:
        return False
    query = select(KifuNameResearchEvidence.research_payload).where(
        KifuNameResearchEvidence.decision_kind == "composed")
    if key == "base_name_id":
        # Only current verified names constrain the live base version. Historical
        # evidence still protects its base evidence row from deletion below.
        query = query.where(KifuNameResearchEvidence.id.in_(select(KifuRawEventName.evidence_id).where(
            KifuRawEventName.status == "verified")))
    payloads = conn.scalars(query)
    for payload in payloads:
        if not isinstance(payload, dict):
            continue
        dependency = ((payload.get("composition") or {}).get("dependencies") or {})
        if dependency.get(key) != row_id:
            continue
        if before_image is None or not (
            before_image.get("event_id") == dependency.get("series_event_id")
            and before_image.get("lang") == payload.get("candidate", {}).get("lang")
            and before_image.get("revision") == dependency.get("base_revision")
        ):
            return True
        if key == "base_name_id":
            if (before_image.get("status") != "verified"
                    or before_image.get("evidence_id") != dependency.get("base_evidence_id")):
                return True
        else:
            candidate = (before_image.get("research_payload") or {}).get("candidate")
            if (before_image.get("review_status") != "approved" or not isinstance(candidate, dict)
                    or base_candidate_sha256(candidate) != dependency.get("base_candidate_sha256")):
                return True
    return False


def _check_canonical_correction_undo(conn, batch) -> None:
    """This correction has no post-commit rollback, including child-only undo."""
    artifact = batch["reviewed_artifact"]
    if not isinstance(artifact, dict):
        return
    bundle = artifact.get("bundle")

    def correction_candidate(candidate):
        marker = candidate.get("first_pass_correction") if isinstance(candidate, dict) else None
        return isinstance(marker, dict) and marker.get("version") == _NUMADATE_CORRECTION_MARKER

    blocked = (artifact.get("format") == "kifu-numadate-canonical-correction-v1"
               or "canonical_correction_parent" in artifact
               or isinstance(bundle, dict) and any(
                   correction_candidate(candidate) for candidate in bundle.get("candidates", ())))
    if not blocked:
        # A stripped child binding must not turn the immutable creation journal
        # into an ordinary name undo, even if its bundle marker was also lost.
        evidence_images = conn.scalars(select(KifuNameChange.after_image).where(
            KifuNameChange.batch_id == batch["id"],
            KifuNameChange.target_table == KifuNameResearchEvidence.__tablename__))
        blocked = any(correction_candidate((image.get("research_payload") or {}).get("candidate"))
                      for image in evidence_images if isinstance(image, dict))
    _fail(not blocked, "Numadate canonical correction v1 does not support undo")


def undo_batch(engine, batch_id: int, *, emergency_invalidate_search: bool = False) -> dict:
    """Undo each unchanged after-image in reverse order, retaining later edits."""
    _fail(type(emergency_invalidate_search) is bool, "emergency invalidation must be a boolean")
    context = _locked_write(engine, search_operation=("name_undo", {"batch_id": batch_id}))
    with context as conn:
        batch = conn.execute(select(KifuNameBatch).where(KifuNameBatch.id == batch_id)).mappings().one_or_none()
        _fail(batch is not None, f"batch {batch_id} not found")
        _check_canonical_correction_undo(conn, batch)
        bundle = batch["reviewed_artifact"].get("bundle")
        _fail(isinstance(bundle, dict) and canonical_sha256(bundle) == batch["bundle_sha256"],
              "batch artifact changed")
        has_selection_change = conn.execute(select(KifuNameChange.id).where(
            KifuNameChange.batch_id == batch_id,
            KifuNameChange.target_table == KifuAlbumEventSelection.__tablename__).limit(1)).first()
        _fail(has_selection_change is None or bundle.get("bundle_format") == 4,
              "selected event artifact changed")
        if batch["status"] == "undone":
            return {"batch_id": batch_id, "status": "already_undone", "reverted": 0,
                    "already_reverted": 0, "skipped": 0}
        if isinstance(bundle, dict) and bundle.get("bundle_format") == 4:
            _fail(batch["status"] == "applied", "v4 batch is not applied")
            _fail(canonical_sha256(bundle) == batch["bundle_sha256"], "v4 batch artifact changed")
            _check_applied_v4(conn, batch, bundle)
            changes = conn.execute(select(KifuNameChange).where(KifuNameChange.batch_id == batch_id)
                                   .order_by(KifuNameChange.sequence.desc())).mappings().all()
            try:
                for change in changes:
                    table = _UNDO_TABLES.get(change["target_table"])
                    _fail(table is not None, f"undo target table is not allowlisted: {change['target_table']}")
                    _fail(_image(conn, table, change["target_row_id"]) == change["after_image"],
                          "v4 batch after-image changed")
                    _fail(not _retained_composition_dependency(
                        conn, table, change["target_row_id"], change["before_image"]),
                          "retained composed evidence blocks atomic v4 undo")
                    before = change["before_image"]
                    if before is None:
                        conn.execute(table.delete().where(_primary_key(table) == change["target_row_id"]))
                    else:
                        conn.execute(table.update().where(_primary_key(table) == change["target_row_id"])
                                     .values(**_values_for_table(table, before)))
            except IntegrityError as exc:
                raise BatchError("dependent row blocks atomic v4 undo") from exc
            conn.execute(KifuNameBatch.__table__.update().where(KifuNameBatch.id == batch_id)
                         .values(status="undone"))
            result = {"batch_id": batch_id, "status": "undone", "reverted": len(changes),
                      "already_reverted": 0, "skipped": 0}
            return result
        _fail(batch["status"] in {"applied", "partial_undo"}, "batch is not applied")
        changes = conn.execute(select(KifuNameChange).where(KifuNameChange.batch_id == batch_id)
                               .order_by(KifuNameChange.sequence.desc())).mappings().all()
        reverted = skipped = already_reverted = 0
        for change in changes:
            table = _UNDO_TABLES.get(change["target_table"])
            _fail(table is not None, f"undo target table is not allowlisted: {change['target_table']}")
            current = _image(conn, table, change["target_row_id"])
            if current == change["before_image"]:
                already_reverted += 1
                continue
            if current != change["after_image"]:
                skipped += 1
                continue
            if _retained_composition_dependency(conn, table, change["target_row_id"], change["before_image"]):
                skipped += 1
                continue
            try:
                with conn.begin_nested():
                    before = change["before_image"]
                    if before is None:
                        conn.execute(table.delete().where(_primary_key(table) == change["target_row_id"]))
                    else:
                        conn.execute(table.update().where(_primary_key(table) == change["target_row_id"])
                                     .values(**_values_for_table(table, before)))
            except IntegrityError:
                # A later edit may still reference this row. Never delete it.
                skipped += 1
                continue
            reverted += 1
        status = "undone" if skipped == 0 else "partial_undo"
        conn.execute(KifuNameBatch.__table__.update().where(KifuNameBatch.id == batch_id).values(status=status))
        result = {"batch_id": batch_id, "status": status, "reverted": reverted,
                  "already_reverted": already_reverted, "skipped": skipped}
        return result
