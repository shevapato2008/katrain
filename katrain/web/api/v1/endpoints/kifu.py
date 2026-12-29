"""REST API endpoints for the kifu album (tournament game records) module."""

from copy import deepcopy
from typing import Annotated, Optional, List
import hashlib
import re
from time import perf_counter

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import case, false, func, or_, select
from sqlalchemy.orm import Session, defer, load_only
from starlette.concurrency import run_in_threadpool
from katrain.core.sgf_parser import SGF
from katrain.cron.kifu_parameters import (
    KIFU_MODEL_SHA256,
    KIFU_VISITS,
    ParameterError,
    resolve_parameters,
    validate_parameters,
)
from katrain.kifu_ingest.ranks import display_rank_for_game_slot

from katrain.web.core.db import SessionLocal, get_db
from katrain.web.core.models_db import (
    KifuAlbum,
    KifuAlbumEventSelection,
    KifuAnalysisJob,
    KifuAnalysisMove,
    KifuEvent,
)
from katrain.web.core.repository import RemoteServiceUnavailableError
from katrain.web.kifu.identity import (
    LANGUAGES,
    name_display_language,
    display_event_name,
    display_maps,
    live_event_selections,
    matching_entity_ids,
    obscured_program_event_ids,
    resolve_strict_display,
    strict_display_maps,
    strict_matching_names,
    strict_raw_player_search_clause,
    strict_raw_event_search_clause,
    strict_names_enabled,
    strict_selected_event_search_ids,
)
from katrain.web.kifu.name_parse import parse_event, parse_player
from katrain.web.kifu.player_ranks import lookup_album_rank_snapshots
from katrain.web.kifu.round_names import display_round_name
from katrain.web.kifu.library import report_availability
from katrain.web.kifu.library_search import HISTORICAL_PLAYER_ALIASES, public_player_id, unique_exact_player_id
from katrain.web.kifu.library import begin_read_snapshot
from katrain.web.kifu.name_candidates import canonical_sha256
from katrain.web.core.config import settings
from katrain.web.kifu.search_documents import (
    SCHEMA_VERSION,
    SYNC_STATE_DOCUMENT_ID,
    term_document_id,
    alias_document_id,
    public_player_document_id,
)
from katrain.web.kifu.search_es import MAX_RESULT_WINDOW, SearchUnavailable
from katrain.web.kifu.search_terms import compile_query, merge_classifications

router = APIRouter()

_HISTORICAL_PLAYER_ALIASES = HISTORICAL_PLAYER_ALIASES
_MAX_PRE_EXCLUDED_DUPLICATES = 10000


def _obscured_program_event_ids_loaded(db: Session, albums: list, selected_events: dict) -> set[int]:
    """Use SGF content already loaded for the list preview and analysis status."""
    candidates = [album for album in albums if album.event == "GNUGo3.8" and album.id not in selected_events]
    if not candidates:
        return set()
    obscured = {
        album_id
        for (album_id,) in db.query(KifuAlbumEventSelection.album_id).filter(
            KifuAlbumEventSelection.album_id.in_([album.id for album in candidates])
        )
    }
    for album in candidates:
        try:
            names = SGF.parse_sgf(album.sgf_content).get_list_property("GN") or []
        except Exception:
            obscured.add(album.id)
            continue
        if (
            names
            and names[0] == "GNUGo3.8"
            and any(
                name
                and name != names[0]
                and parse_event(name, None).category not in {"program_source_label", "corrupt_data"}
                for name in names[1:]
            )
        ):
            obscured.add(album.id)
    return obscured


def _cloud_search_unavailable(exc):
    if not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code != 503:
        return False
    try:
        payload = exc.response.json()
    except ValueError:
        return False
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return isinstance(detail, dict) and detail.get("code") in {"search_unavailable", "search_index_pending"}


async def _from_dispatcher(call, not_found_detail: str):
    """Board proxy: distinguish cloud HTTP failure from an unreachable cloud."""
    try:
        return await call()
    except RemoteServiceUnavailableError as exc:
        if _cloud_search_unavailable(exc.__cause__):
            raise _search_unavailable() from exc
        code = "kifu_cloud_error" if isinstance(exc.__cause__, httpx.HTTPStatusError) else "kifu_cloud_unreachable"
        raise HTTPException(status_code=503, detail={"code": code, "message": str(exc)}) from exc
    except httpx.HTTPStatusError as exc:
        if _cloud_search_unavailable(exc):
            raise _search_unavailable() from exc
        status = exc.response.status_code
        detail = not_found_detail if status == 404 else f"Remote kifu request failed ({status})"
        raise HTTPException(status_code=status, detail=detail) from exc


class KifuAlbumSummary(BaseModel):
    """Summary response for kifu album listing (excludes sgf_content)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    player_black: str
    player_white: str
    black_rank: Optional[str]
    white_rank: Optional[str]
    event: Optional[str]
    result: Optional[str]
    rules: Optional[str]
    date_played: Optional[str]
    komi: Optional[float]
    handicap: int
    board_size: int
    round_name: Optional[str]
    move_count: int
    display_player_black: str = ""
    display_player_white: str = ""
    display_black_rank: Optional[str] = None
    display_white_rank: Optional[str] = None
    black_rank_origin: str = "unknown"
    white_rank_origin: str = "unknown"
    black_rank_source: Optional[dict] = None
    white_rank_source: Optional[dict] = None
    display_event: Optional[str] = None
    display_round_name: Optional[str] = None
    sources: List[str] = Field(default_factory=list)
    has_analysis: bool = False


class KifuAlbumDetail(KifuAlbumSummary):
    """Full response including SGF content."""

    place: Optional[str]
    rules: Optional[str]
    source: Optional[str]
    sgf_content: str
    display_duplicate: Optional[dict] = None


class KifuAlbumListResponse(BaseModel):
    """Paginated list response."""

    items: List[KifuAlbumSummary]
    total: int
    page: int
    page_size: int
    preview: Optional[KifuAlbumDetail] = None


_PAGE_ALBUM_COLUMNS = (
    KifuAlbum.id,
    KifuAlbum.player_black,
    KifuAlbum.black_player_id,
    KifuAlbum.white_player_id,
    KifuAlbum.player_white,
    KifuAlbum.black_rank,
    KifuAlbum.white_rank,
    KifuAlbum.event,
    KifuAlbum.result,
    KifuAlbum.rules,
    KifuAlbum.date_played,
    KifuAlbum.komi,
    KifuAlbum.handicap,
    KifuAlbum.board_size,
    KifuAlbum.round_name,
    KifuAlbum.move_count,
    KifuAlbum.place,
    KifuAlbum.source,
    KifuAlbum.sgf_content,
    KifuAlbum.source_path,
    KifuAlbum.duplicate_of_id,
    KifuAlbum.list_hidden_reason,
)


@router.get("/albums/{album_id}/analysis")
async def get_kifu_analysis(request: Request, album_id: int, db: Session = Depends(get_db)):
    """Read the current pinned analysis; exact duplicates share their canonical job.

    analysis_parameters is the validated stored engine-input snapshot, never the
    album's raw metadata. Invalid/missing proof returns rules_unresolved, an
    actionable parameter_error and no moves. Album/SGF reading remains available.
    """
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        return await _from_dispatcher(
            lambda: dispatcher.kifu_get_analysis(album_id), f"Kifu album {album_id} not found"
        )

    album = db.query(KifuAlbum).filter(KifuAlbum.id == album_id).first()
    if album is None:
        raise HTTPException(status_code=404, detail=f"Kifu album {album_id} not found")
    canonical_id = album.duplicate_of_id or album.id
    canonical = album if canonical_id == album.id else db.query(KifuAlbum).filter(KifuAlbum.id == canonical_id).first()
    if canonical is None or canonical.duplicate_of_id is not None:
        raise HTTPException(status_code=409, detail="Canonical kifu album is invalid")
    sgf_sha256 = hashlib.sha256(canonical.sgf_content.encode("utf-8")).hexdigest()
    # A duplicate link is only valid while both SGF payloads remain byte-identical.
    if album.id != canonical_id and album.sgf_content != canonical.sgf_content:
        canonical_id = album.id
        canonical = album
        sgf_sha256 = hashlib.sha256(album.sgf_content.encode("utf-8")).hexdigest()
    job = (
        db.query(KifuAnalysisJob)
        .filter(
            KifuAnalysisJob.album_id == canonical_id,
            KifuAnalysisJob.sgf_sha256 == sgf_sha256,
            KifuAnalysisJob.model_sha256 == KIFU_MODEL_SHA256,
            KifuAnalysisJob.requested_visits == KIFU_VISITS,
        )
        .first()
    )
    parameters = None
    parameter_error = None
    try:
        if job is None or (job.status == "failed" and job.analysis_parameters is None):
            # Preserve the metadata diagnostic when admission couldn't create
            # an engine-input snapshot. Only stored snapshots establish proof.
            resolve_parameters(canonical.sgf_content)
        if job is not None:
            parameters = validate_parameters(canonical.sgf_content, job.analysis_parameters)
    except ParameterError as exc:
        parameter_error = exc.as_dict()
    moves = (
        []
        if job is None or parameter_error
        else (
            db.query(KifuAnalysisMove)
            .filter(KifuAnalysisMove.job_id == job.id)
            .order_by(KifuAnalysisMove.move_number)
            .all()
        )
    )
    if parameters and any(row.parameter_sha256 != parameters["parameter_sha256"] for row in moves):
        parameter_error = {
            "code": "parameter_mismatch",
            "message": "Stored positions use stale or unverified parameters",
        }
        parameters = None
        moves = []
    complete = bool(
        job
        and len(moves) == job.total_moves + 1
        and all(row.move_number == number and row.root_visits >= KIFU_VISITS for number, row in enumerate(moves))
    )
    status = job.status if job else "unavailable"
    error_message = job.error_message if job else None
    if parameter_error:
        status = "rules_unresolved"
        error_message = parameter_error["message"]
    if status == "completed" and not complete:
        status = "failed"
        error_message = "Stored analysis is incomplete"
    fields = (
        "move_number",
        "actual_move",
        "actual_player",
        "winrate",
        "score_lead",
        "visits",
        "root_visits",
        "top_moves",
        "ownership",
        "delta_score",
        "delta_winrate",
        "grade",
        "points_lost",
        "points_lost_source",
        "is_top_move",
        "top_prior",
        "brilliance",
    )
    return {
        "album_id": album_id,
        "canonical_album_id": canonical_id,
        "sgf_sha256": sgf_sha256,
        "model_sha256": KIFU_MODEL_SHA256,
        "requested_visits": KIFU_VISITS,
        "status": status,
        "analysis_parameters": parameters,
        "parameters_valid": parameters is not None,
        "parameters_verified": bool(parameters and parameters["verified"]),
        "parameter_error": parameter_error,
        "total_moves": job.total_moves if job else canonical.move_count,
        "analyzed_moves": job.analyzed_moves if job and not parameter_error else 0,
        "error_message": error_message,
        "moves": [{field: getattr(row, field) for field in fields} for row in moves if row.root_visits >= KIFU_VISITS],
    }


def get_kifu_session_factory():
    """Inject a factory, never a Session created on a dependency worker thread."""
    return SessionLocal


@router.get("/search-ready")
async def kifu_search_ready(request: Request):
    """Expose the active reader target and synchronization gate."""
    backend = settings.KIFU_SEARCH_BACKEND
    runtime_signature = hashlib.sha256(f"{SCHEMA_VERSION}:{strict_names_enabled()}".encode()).hexdigest()
    value = {
        "backend": backend,
        "enabled": backend == "elasticsearch",
        "runtime_policy_signature": runtime_signature,
        "policy_signature": None,
        "kifu_search_ready": backend == "legacy",
        "ready": backend == "legacy",
        "initial_coverage_complete": backend == "legacy",
        "phase": backend,
    }
    if backend == "legacy":
        return JSONResponse(content=value)
    try:
        client = request.app.state.kifu_search_client
        state = await client.get_document(SYNC_STATE_DOCUMENT_ID)
        source = state.get("_source", {})
        value.update(
            index=state.get("_index"),
            schema_version=source.get("schema_version"),
            strict_mode=source.get("strict_mode"),
            policy_signature=hashlib.sha256(
                f"{source.get('schema_version')}:{source.get('strict_mode')}".encode()
            ).hexdigest(),
            sync_state={key: source.get(key) for key in ("status", "epoch", "operation_type", "target_index")},
            phase=source.get("status", "unavailable"),
        )
        _checked_search_state(state)
        value.update(kifu_search_ready=True, ready=True, initial_coverage_complete=True, phase="ready")
        return JSONResponse(content=value)
    except (SearchUnavailable, AttributeError, KeyError, TypeError, ValueError):
        value.update(kifu_search_ready=False, ready=False, initial_coverage_complete=False)
        return JSONResponse(status_code=503, content=value)


def read_in_owned_session(session_factory, *, submitted_at, timings, **params):
    """Construct, read and close each local Session on the same bounded pool worker."""
    started = perf_counter()
    timings["kifu_queue"] = (started - submitted_at) * 1000
    try:
        with session_factory() as db:
            return read_album_page(db, timings=timings, **params)
    finally:
        timings["kifu_worker"] = (perf_counter() - started) * 1000


@router.get("/albums", response_model=KifuAlbumListResponse)
async def list_kifu_albums(
    request: Request,
    response: Response = None,
    q: Optional[str] = Query(None, description="Search query (fuzzy match on player names, event, date)"),
    player_id: Annotated[int | None, Query(ge=1, description="Filter a public player identity")] = None,
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    lang: str = "cn",
    session_factory=Depends(get_kifu_session_factory),
):
    """List records; local synchronous database work stays off the event loop."""
    started = perf_counter()
    if q is not None:
        q = q.strip()
        if not q:
            q = None
    _validate_list_params(q, player_id, lang)
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        params = {"q": q, "page": page, "page_size": page_size, "lang": lang}
        if player_id is not None:
            params["player_id"] = player_id
        return await _from_dispatcher(lambda: dispatcher.kifu_list_albums(**params), "Kifu albums not found")
    params = dict(q=q, player_id=player_id, page=page, page_size=page_size, lang=lang)
    timings = {}
    if settings.KIFU_SEARCH_BACKEND == "elasticsearch":
        client = getattr(request.app.state, "kifu_search_client", None)
        if client is None:
            raise _search_unavailable()
        result = await read_album_page_elasticsearch(client, session_factory, timings=timings, **params)
    else:
        result = await run_in_threadpool(
            read_in_owned_session, session_factory, submitted_at=perf_counter(), timings=timings, **params
        )
    # Final ASGI sending is outside this handler; complete HTTP is measured by
    # the fixed-arrival client and the existing lightweight timing middleware.
    timings["kifu_handler"] = (perf_counter() - started) * 1000
    if response is not None:
        response.headers["Server-Timing"] = ", ".join(
            f"{name};dur={duration:.3f}" for name, duration in timings.items()
        )
    return result


def _validate_list_params(q, player_id, lang):
    if lang not in LANGUAGES:
        raise HTTPException(status_code=422, detail="Unsupported language")
    if q is not None and len(q) > 200:
        raise HTTPException(status_code=422, detail="Search query too long")
    if player_id is not None and (player_id < 1 or q is not None):
        raise HTTPException(status_code=422, detail="player_id must be positive and cannot be combined with q")


def _search_unavailable():
    return HTTPException(
        status_code=503, detail={"code": "search_unavailable", "message": "Kifu search is unavailable"}
    )


class SearchStalePage(SearchUnavailable):
    """Search page includes deleted, hidden, or deduplicated albums not yet synced to ES."""

    def __init__(self, message: str, stale_ids=()):
        super().__init__(message)
        self.stale_ids = tuple(stale_ids)


def _checked_search_state(document):
    value = document.get("_source", {})
    if (
        document.get("found") is False
        or "error" in document
        or value.get("doc_kind") != "sync_state"
        or value.get("schema_version") != SCHEMA_VERSION
        or value.get("strict_mode") is not strict_names_enabled()
        or value.get("status") != "ready"
        or type(value.get("epoch")) is not int
        or value["epoch"] < 0
        or not document.get("_index")
        or value.get("target_index") != document["_index"]
    ):
        raise SearchUnavailable("Search synchronization state is not ready")
    return value


def _metadata_document_ids(q, player_id):
    ids = [SYNC_STATE_DOCUMENT_ID]
    if player_id is not None:
        ids.append(public_player_document_id(player_id))
    elif q:
        ids.append(term_document_id(q))
        if not strict_names_enabled():
            ids.append(alias_document_id(q))
        q_clean = q.strip()
        q_condensed = re.sub(r"\s+", "", q_clean)
        if q_condensed and q_condensed.lower() != q_clean.lower():
            ids.append(term_document_id(q_condensed))
            if not strict_names_enabled():
                ids.append(alias_document_id(q_condensed))
    return ids


async def _load_search_context(client, ids, q, player_id, lang):
    result = await client.mget(ids)
    docs = result.get("docs")
    if not isinstance(docs, list) or len(docs) != len(ids):
        raise SearchUnavailable("Incomplete search metadata")
    for ident, doc in zip(ids, docs):
        if not isinstance(doc, dict) or doc.get("_id") != ident or "error" in doc or type(doc.get("found")) is not bool:
            raise SearchUnavailable("Search metadata item failed")
    state = _checked_search_state(docs[0])
    index, epoch = docs[0]["_index"], state["epoch"]
    if any(doc.get("_index") != index for doc in docs):
        raise SearchUnavailable("Search metadata changed index")
    payloads = [doc.get("_source", {}) if doc["found"] else {} for doc in docs[1:]]
    if player_id is not None:
        classification = payloads[0].get("classification", payloads[0])
    else:
        plans = [payload.get("classification", payload) for payload in payloads]
        classification = merge_classifications(*plans) if plans else {}
    classification = {
        "strict": strict_names_enabled(),
        **classification,
        "include_provisional": not strict_names_enabled() and name_display_language(lang) == "cn",
    }
    compiled = compile_query(classification, q, player_id)
    return index, epoch, compiled, state


def _pre_search_pg_guards(session_factory, player_id, state):
    diag = state.get("diagnostics") if isinstance(state, dict) else None
    verification = diag.get("verification") if isinstance(diag, dict) else None
    expected_dup_sha = verification.get("duplicate_ids_sha256") if isinstance(verification, dict) else None
    if session_factory is None or (player_id is None and not isinstance(expected_dup_sha, str)):
        return True, set()
    with session_factory() as db:
        begin_read_snapshot(db)
        if player_id is not None and not public_player_id(db, player_id):
            return False, set()
        if isinstance(expected_dup_sha, str):
            dup_ids = sorted(db.scalars(select(KifuAlbum.id).where(KifuAlbum.duplicate_of_id.is_not(None))))
            if canonical_sha256(dup_ids) != expected_dup_sha:
                return True, set(dup_ids)
    return True, set()


async def _run_pre_search_pg_guards(session_factory, player_id, state):
    diag = state.get("diagnostics") if isinstance(state, dict) else None
    verification = diag.get("verification") if isinstance(diag, dict) else None
    expected_dup_sha = verification.get("duplicate_ids_sha256") if isinstance(verification, dict) else None
    if session_factory is None or (player_id is None and not isinstance(expected_dup_sha, str)):
        return True, set()
    return await run_in_threadpool(_pre_search_pg_guards, session_factory, player_id, state)


async def read_album_page_elasticsearch(
    client, session_factory, *, q=None, player_id=None, page=1, page_size=20, lang="cn", timings=None
):
    """Read one concrete index, enrich this PG page, then reject concurrent writes."""
    _validate_list_params(q, player_id, lang)
    timings = {} if timings is None else timings
    max_visibility_retries = 2
    max_pruned_restarts = 1
    try:
        started = perf_counter()
        ids = _metadata_document_ids(q, player_id)
        index, epoch, compiled, state = await _load_search_context(client, ids, q, player_id, lang)
        timings["kifu_term"] = (perf_counter() - started) * 1000
        player_public, pre_excluded_ids = await _run_pre_search_pg_guards(session_factory, player_id, state)
        offset = (page - 1) * page_size
        excluded_ids: set[int] = set()
        visibility_retries = 0
        pruned_restarts = 0

        async def _reload_if_pruned(exc):
            nonlocal index, epoch, compiled, state, player_public, pre_excluded_ids
            nonlocal visibility_retries, pruned_restarts
            if exc.status_code != 404 or pruned_restarts >= max_pruned_restarts:
                raise exc
            term_started = perf_counter()
            new_index, new_epoch, new_compiled, new_state = await _load_search_context(client, ids, q, player_id, lang)
            timings["kifu_term"] = (perf_counter() - term_started) * 1000
            if new_index == index:
                raise exc
            pruned_restarts += 1
            visibility_retries = 0
            excluded_ids.clear()
            index, epoch, compiled, state = new_index, new_epoch, new_compiled, new_state
            player_public, pre_excluded_ids = await _run_pre_search_pg_guards(session_factory, player_id, state)

        while True:
            if not player_public:
                started = perf_counter()
                try:
                    final = await client.get_document(SYNC_STATE_DOCUMENT_ID, index=index)
                except SearchUnavailable as exc:
                    await _reload_if_pruned(exc)
                    continue
                final_state = _checked_search_state(final)
                if final["_index"] != index or final_state["epoch"] != epoch:
                    raise SearchUnavailable("Search changed during the request")
                timings["kifu_state_final"] = (perf_counter() - started) * 1000
                return KifuAlbumListResponse(items=[], total=0, page=page, page_size=page_size, preview=None)

            all_excluded = pre_excluded_ids | excluded_ids
            effective_compiled = compiled
            if all_excluded:
                sorted_excluded = sorted(all_excluded)
                query = deepcopy(compiled["query"])
                must_not = query["bool"].setdefault("must_not", [])
                for start in range(0, len(sorted_excluded), _MAX_PRE_EXCLUDED_DUPLICATES):
                    must_not.append(
                        {"terms": {"album_id": sorted_excluded[start : start + _MAX_PRE_EXCLUDED_DUPLICATES]}}
                    )
                effective_compiled = {**compiled, "query": query}
            body = {**effective_compiled, "track_total_hits": True, "size": page_size}
            if offset + page_size > MAX_RESULT_WINDOW:
                body["size"] = 0
            else:
                body["from"] = offset
            started = perf_counter()
            try:
                found = await client.search(body, index=index)
            except SearchUnavailable as exc:
                await _reload_if_pruned(exc)
                continue
            timings["kifu_es"] = (perf_counter() - started) * 1000
            total = found.get("hits", {}).get("total", {})
            hits = found.get("hits", {}).get("hits")
            if (
                found.get("timed_out") is not False
                or found.get("_shards", {}).get("failed") != 0
                or total.get("relation") != "eq"
                or type(total.get("value")) is not int
                or total["value"] < 0
                or not isinstance(hits, list)
            ):
                raise SearchUnavailable("Incomplete search response")
            if body["size"] == 0 and offset < total["value"]:
                raise SearchUnavailable("Search result window is too small")
            expected = max(0, min(page_size, total["value"] - offset))
            if len(hits) != expected:
                raise SearchUnavailable("Incomplete search page")
            started = perf_counter()
            try:
                if hits:
                    page_result = await run_in_threadpool(
                        _enrich_elasticsearch_page, session_factory, hits, total["value"], page, page_size, lang
                    )
                else:
                    page_result = KifuAlbumListResponse(items=[], total=total["value"], page=page, page_size=page_size)
            except SearchStalePage as stale:
                if not stale.stale_ids or visibility_retries >= max_visibility_retries:
                    raise
                term_started = perf_counter()
                new_index, new_epoch, new_compiled, new_state = await _load_search_context(
                    client, ids, q, player_id, lang
                )
                timings["kifu_term"] = (perf_counter() - term_started) * 1000
                visibility_retries += 1
                if new_index != index:
                    excluded_ids.clear()
                    index, epoch, compiled, state = new_index, new_epoch, new_compiled, new_state
                else:
                    previous_count = len(excluded_ids)
                    excluded_ids.update(stale.stale_ids)
                    if len(excluded_ids) == previous_count:
                        raise
                    epoch, compiled, state = new_epoch, new_compiled, new_state
                player_public, pre_excluded_ids = await _run_pre_search_pg_guards(session_factory, player_id, state)
                continue
            timings["kifu_enrich"] = (perf_counter() - started) * 1000
            started = perf_counter()
            try:
                final = await client.get_document(SYNC_STATE_DOCUMENT_ID, index=index)
            except SearchUnavailable as exc:
                await _reload_if_pruned(exc)
                continue
            final_state = _checked_search_state(final)
            if final["_index"] != index or final_state["epoch"] != epoch:
                raise SearchUnavailable("Search changed during the request")
            timings["kifu_state_final"] = (perf_counter() - started) * 1000
            return page_result
    except (SearchUnavailable, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        raise _search_unavailable() from exc


def _enrich_elasticsearch_page(session_factory, hits, total, page, page_size, lang):
    sources = [hit["_source"] for hit in hits]
    ids = [source["album_id"] for source in sources]
    if len(ids) != len(set(ids)) or any(type(ident) is not int for ident in ids):
        raise SearchUnavailable("Invalid album search page")
    with session_factory() as db:
        begin_read_snapshot(db)
        records = {
            record.id: record
            for record in db.query(KifuAlbum)
            .options(load_only(*_PAGE_ALBUM_COLUMNS))
            .filter(KifuAlbum.id.in_(ids))
            .all()
        }
        stale_ids = tuple(
            ident
            for ident in ids
            if ident not in records
            or records[ident].duplicate_of_id is not None
            or records[ident].list_hidden_reason is not None
        )
        if stale_ids:
            raise SearchStalePage("Search page visibility changed", stale_ids)
        albums = [records[ident] for ident in ids]
        availability = report_availability(db, albums, KIFU_MODEL_SHA256, KIFU_VISITS)
        ranks = lookup_album_rank_snapshots(db.connection(), ids)
        items = []
        for record, source in zip(albums, sources):
            display = source["display"][name_display_language(lang)]
            items.append(
                _summary(
                    record,
                    (display["player_black"], display["player_white"], display["event"]),
                    source["metadata"]["sources"],
                    lang,
                    rank_snapshots=ranks,
                ).model_copy(update={"has_analysis": availability[record.id]})
            )
        preview = KifuAlbumDetail.model_validate(
            {
                **items[0].model_dump(),
                "place": albums[0].place,
                "source": albums[0].source,
                "sgf_content": albums[0].sgf_content,
            }
        )
        return KifuAlbumListResponse(items=items, total=total, page=page, page_size=page_size, preview=preview)


def read_album_page(db, *, q=None, player_id=None, page=1, page_size=20, lang="cn", timings=None):
    """The explicit legacy backend has no prepared-schema dependency."""
    return read_album_page_legacy(
        db, q=q, player_id=player_id, page=page, page_size=page_size, lang=lang, timings=timings
    )


def read_album_page_legacy(db, *, q=None, player_id=None, page=1, page_size=20, lang="cn", timings=None):
    """Synchronous local list core, retaining the existing page and preview contract."""
    _validate_list_params(q, player_id, lang)
    begin_read_snapshot(db)
    timings = {} if timings is None else timings
    requested_lang = lang
    lang = name_display_language(lang)
    orthographic_batch_contexts = {}

    query = db.query(KifuAlbum).options(defer(KifuAlbum.search_text))
    visible = (KifuAlbum.duplicate_of_id.is_(None), KifuAlbum.list_hidden_reason.is_(None))
    query = query.filter(*visible)
    count_query = db.query(func.count(KifuAlbum.id)).filter(*visible)

    candidate_started = perf_counter()
    exact_id = (
        unique_exact_player_id(
            db, q, strict=strict_names_enabled(), orthographic_batch_contexts=orthographic_batch_contexts
        )
        if q
        else None
    )
    if player_id is not None or exact_id is not None:
        identity_id = player_id if player_id is not None else exact_id
        approved = exact_id is not None or public_player_id(
            db, identity_id, orthographic_batch_contexts=orthographic_batch_contexts
        )
        needle = (
            or_(KifuAlbum.black_player_id == identity_id, KifuAlbum.white_player_id == identity_id)
            if approved
            else false()
        )
        query = query.filter(needle)
        count_query = count_query.filter(needle)
    elif q:
        strict = strict_names_enabled()
        raw_name_rows = []
        player_ids, event_ids, raw_players, raw_event_name_ids = strict_matching_names(
            db, q, raw_name_rows=raw_name_rows, orthographic_batch_contexts=orthographic_batch_contexts
        )
        shared_player_ids = set(player_ids) if len(player_ids) > 1 else set()
        selected_event_ids = strict_selected_event_search_ids(db, q, raw_event_name_ids, event_ids)
        if not strict:
            legacy_players, legacy_events = matching_entity_ids(
                db, q, exact=True, orthographic_batch_contexts=orthographic_batch_contexts
            )
            player_ids |= legacy_players
            event_ids |= legacy_events
        exact_raw_event = bool(raw_event_name_ids) and not player_ids and not event_ids and not raw_players
        exact_player = len(player_ids) == 1 and not event_ids and not raw_players and not raw_event_name_ids
        exact_player_with_raw = (
            len(player_ids) == 1
            and bool(raw_players)
            and not event_ids
            and not raw_event_name_ids
            and not selected_event_ids
        )
        player_only_search = (exact_player or exact_player_with_raw) and not selected_event_ids
        shared_players = bool(shared_player_ids) and not event_ids and not raw_event_name_ids
        if exact_player:
            player_id = next(iter(player_ids))
            needle = or_(KifuAlbum.black_player_id == player_id, KifuAlbum.white_player_id == player_id)
        elif exact_player_with_raw:
            player_id = next(iter(player_ids))
            needle = or_(
                KifuAlbum.black_player_id == player_id,
                KifuAlbum.white_player_id == player_id,
                strict_raw_player_search_clause(db, raw_players, q, names=raw_name_rows),
            )
        elif shared_players:
            needle = or_(
                KifuAlbum.black_player_id.in_(shared_player_ids), KifuAlbum.white_player_id.in_(shared_player_ids)
            )
            if raw_players:
                needle = or_(needle, strict_raw_player_search_clause(db, raw_players, q, names=raw_name_rows))
        elif len(event_ids) == 1 and not player_ids and not raw_players and not raw_event_name_ids:
            needle = KifuAlbum.event_id == next(iter(event_ids))
        elif exact_raw_event:
            needle = strict_raw_event_search_clause(db, raw_event_name_ids)
        else:
            partial_players, partial_events = (set(), set()) if strict else matching_entity_ids(db, q, exact=False)
            terms = (
                (q.lower(),) if strict else (q.lower(), *_HISTORICAL_PLAYER_ALIASES.get(q.removeprefix("本因坊"), ()))
            )
            player_match = or_(
                *(
                    func.lower(field).contains(term, autoescape=True)
                    for field in (KifuAlbum.player_black, KifuAlbum.player_white)
                    for term in terms
                )
            )
            clauses = [KifuAlbum.search_text.contains(q.lower(), autoescape=True), player_match]
            if partial_players:
                clauses.extend(
                    (KifuAlbum.black_player_id.in_(partial_players), KifuAlbum.white_player_id.in_(partial_players))
                )
            if partial_events:
                clauses.append(KifuAlbum.event_id.in_(partial_events))
            if strict or raw_players or raw_event_name_ids:
                if player_ids:
                    clauses.extend(
                        (KifuAlbum.black_player_id.in_(player_ids), KifuAlbum.white_player_id.in_(player_ids))
                    )
                if event_ids:
                    clauses.append(KifuAlbum.event_id.in_(event_ids))
                if raw_players:
                    clauses.append(strict_raw_player_search_clause(db, raw_players, q, names=raw_name_rows))
                if raw_event_name_ids:
                    clauses.append(strict_raw_event_search_clause(db, raw_event_name_ids))
            needle = or_(*clauses)
            query = query.order_by(case((player_match, 0), else_=1))
        if selected_event_ids and not shared_players:
            needle = or_(needle, KifuAlbum.id.in_(selected_event_ids))
        if not strict and lang == "cn" and not exact_raw_event and not shared_players and not player_only_search:
            from katrain.web.kifu.first_pass_cn import search_raw_names, valid_override_search_ids

            provisional_players, provisional_events, provisional_albums = search_raw_names(q)
            if provisional_players:
                needle = or_(
                    needle,
                    KifuAlbum.player_black.in_(provisional_players),
                    KifuAlbum.player_white.in_(provisional_players),
                )
            if provisional_events and not exact_player:
                no_selection = ~KifuAlbum.id.in_(db.query(KifuAlbumEventSelection.album_id))
                unlinked_raws = {raw for raw, canonical in provisional_events if canonical is None}
                if unlinked_raws:
                    needle = or_(
                        needle, KifuAlbum.event_id.is_(None) & KifuAlbum.event.in_(unlinked_raws) & no_selection
                    )
                for canonical in {canonical for _, canonical in provisional_events if canonical is not None}:
                    raws = {raw for raw, name in provisional_events if name == canonical}
                    matching_ids = db.query(KifuEvent.id).filter(KifuEvent.canonical_name == canonical)
                    needle = or_(
                        needle, KifuAlbum.event.in_(raws) & KifuAlbum.event_id.in_(matching_ids) & no_selection
                    )
            if provisional_albums and not exact_player:
                verified_albums = valid_override_search_ids(db, provisional_albums)
                if verified_albums:
                    needle = or_(needle, KifuAlbum.id.in_(verified_albums))
        query = query.filter(needle)
        count_query = count_query.filter(needle)

    timings["kifu_candidate"] = (perf_counter() - candidate_started) * 1000

    # Sort by normalized date descending (nulls last), then by id for deterministic pagination
    query = query.order_by(KifuAlbum.date_sort.desc().nulls_last(), KifuAlbum.id.desc())

    # `Query.count()` wraps the *ordered* query in a subquery, so the ORDER BY survives
    # into a COUNT that cannot possibly need it. On the 151k-row production table that
    # cost an external merge sort on disk: 557ms, versus 27ms for a bare COUNT
    # (measured 2026-08-24 with EXPLAIN ANALYZE). Count from a separate unordered query.
    segment_started = perf_counter()
    total = count_query.scalar() or 0
    timings["kifu_count"] = (perf_counter() - segment_started) * 1000
    segment_started = perf_counter()
    records = query.offset((page - 1) * page_size).limit(page_size).all()

    timings["kifu_page"] = (perf_counter() - segment_started) * 1000
    segment_started = perf_counter()
    selected_events = live_event_selections(db, records)
    strict = strict_names_enabled()
    fallback_maps = None if strict else display_maps(db, records, lang, selected_events=selected_events)
    obscured_event_ids = _obscured_program_event_ids_loaded(db, records, selected_events)
    players, events, event_canonical_names, sources, raw_players, raw_events = strict_display_maps(
        db, records, lang, selected_events=selected_events, orthographic_batch_contexts=orthographic_batch_contexts
    )
    timings["kifu_display"] = (perf_counter() - segment_started) * 1000
    segment_started = perf_counter()
    availability = report_availability(db, records, KIFU_MODEL_SHA256, KIFU_VISITS)
    timings["kifu_report"] = (perf_counter() - segment_started) * 1000
    segment_started = perf_counter()
    rank_snapshots = lookup_album_rank_snapshots(db.connection(), [record.id for record in records])
    timings["kifu_rank"] = (perf_counter() - segment_started) * 1000
    items = [
        _summary_legacy(
            r,
            players,
            events,
            event_canonical_names,
            sources,
            lang,
            round_lang=requested_lang,
            raw_players=raw_players,
            raw_events=raw_events,
            obscured_event_ids=obscured_event_ids,
            selected_events=selected_events,
            fallback_maps=fallback_maps,
            rank_snapshots=rank_snapshots,
        ).model_copy(update={"has_analysis": availability[r.id]})
        for r in records
    ]
    preview = (
        None
        if not records
        else KifuAlbumDetail.model_validate(
            {
                **items[0].model_dump(),
                "place": records[0].place,
                "source": records[0].source,
                "sgf_content": records[0].sgf_content,
            }
        )
    )
    return KifuAlbumListResponse(
        items=items,
        preview=preview,
        total=total,
        page=page,
        page_size=page_size,
    )


def _direct_kifu_db():
    """Production receives a factory; explicit Sessions remain a direct-call seam."""
    return None


@router.get("/albums/{album_id}", response_model=KifuAlbumDetail)
async def get_kifu_album(
    request: Request,
    album_id: int,
    lang: str = "cn",
    db: Session = Depends(_direct_kifu_db),
    session_factory=Depends(get_kifu_session_factory),
):
    """Get a single kifu album record with full SGF content."""
    if lang not in LANGUAGES:
        raise HTTPException(status_code=422, detail="Unsupported language")
    # Board mode: delegate to repository dispatcher
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        result = await _from_dispatcher(
            lambda: dispatcher.kifu_get_album(album_id, lang), f"Kifu album {album_id} not found"
        )
        if not result:
            raise HTTPException(status_code=404, detail=f"Kifu album {album_id} not found")
        return result
    if isinstance(db, Session):
        return read_album_detail(db, album_id, lang=lang)
    factory = session_factory if callable(session_factory) else get_kifu_session_factory()
    return await run_in_threadpool(read_detail_in_owned_session, factory, album_id, lang=lang)


def read_detail_in_owned_session(session_factory, album_id, *, lang="cn"):
    with session_factory() as db:
        return read_album_detail(db, album_id, lang=lang)


def read_album_detail(db, album_id, *, lang="cn"):
    return read_album_detail_legacy(db, album_id, lang=lang)


def read_album_detail_legacy(db, album_id, *, lang="cn", _record=None):
    """Explicit original proof reader, also usable for same-snapshot comparison."""
    if lang not in LANGUAGES:
        raise HTTPException(status_code=422, detail="Unsupported language")
    begin_read_snapshot(db)
    requested_lang = lang
    lang = name_display_language(lang)

    record = _record if _record is not None else db.query(KifuAlbum).filter(KifuAlbum.id == album_id).first()
    if not record:
        raise HTTPException(status_code=404, detail=f"Kifu album {album_id} not found")

    selected_events = live_event_selections(db, [record])
    strict = strict_names_enabled()
    fallback_maps = None if strict else display_maps(db, [record], lang, selected_events=selected_events)
    obscured_event_ids = obscured_program_event_ids(db, [record], selected_events=selected_events)
    players, events, event_canonical_names, sources, raw_players, raw_events = strict_display_maps(
        db, [record], lang, selected_events=selected_events
    )
    values = _summary_legacy(
        record,
        players,
        events,
        event_canonical_names,
        sources,
        lang,
        round_lang=requested_lang,
        raw_players=raw_players,
        raw_events=raw_events,
        obscured_event_ids=obscured_event_ids,
        selected_events=selected_events,
        fallback_maps=fallback_maps,
        rank_snapshots=lookup_album_rank_snapshots(db.connection(), [record.id]),
    ).model_dump()
    values["has_analysis"] = report_availability(db, [record], KIFU_MODEL_SHA256, KIFU_VISITS)[record.id]
    return KifuAlbumDetail.model_validate(
        {
            **values,
            "place": record.place,
            "source": record.source,
            "sgf_content": record.sgf_content,
            "display_duplicate": _display_duplicate(db, record.id),
        }
    )


def _summary_legacy(
    record: KifuAlbum,
    players: dict[int, str],
    events: dict[int, str],
    event_canonical_names: dict[int, str],
    sources: dict[int, list[str]],
    lang: str,
    *,
    round_lang: str | None = None,
    raw_players: dict[str, str] | None = None,
    raw_events: dict[str, str] | None = None,
    obscured_event_ids: set[int] | None = None,
    selected_events: dict[int, tuple[str, int | None]] | None = None,
    fallback_maps: tuple | None = None,
    rank_snapshots: dict | None = None,
) -> KifuAlbumSummary:
    black = parse_player(record.player_black, record.black_rank)
    white = parse_player(record.player_white, record.white_rank)
    strict = raw_players is not None and raw_events is not None
    fallback_names = None
    if fallback_maps is not None:
        fallback_players, fallback_events, fallback_canonical, _, event_hints = fallback_maps
        if lang == "cn":
            from katrain.web.kifu.first_pass_cn import player_name

            black_raw_hint = player_name(record.player_black)
            white_raw_hint = player_name(record.player_white)
        else:
            black_raw_hint = white_raw_hint = None
        linked_canonical = fallback_canonical.get(record.event_id)
        if record.event_id in fallback_events:
            fallback_event = display_event_name(
                record.event, fallback_events[record.event_id], lang, linked_canonical_name=linked_canonical
            )
        else:
            fallback_event = event_hints.get(record.id) or display_event_name(
                record.event,
                linked_canonical if lang == "cn" else None,
                lang,
                linked_canonical_name=linked_canonical,
            )
        fallback_names = (
            fallback_players.get(record.black_player_id) or black_raw_hint or black.name,
            fallback_players.get(record.white_player_id) or white_raw_hint or white.name,
            fallback_event,
        )
    if strict:
        black_name, white_name, displayed_event = resolve_strict_display(
            record,
            lang,
            players,
            events,
            event_canonical_names,
            raw_players,
            raw_events,
            obscured_event_ids=obscured_event_ids,
            selected_events=selected_events,
            fallback_names=fallback_names,
        )
    else:
        black_name = players.get(record.black_player_id, black.name)
        white_name = players.get(record.white_player_id, white.name)
        displayed_event = display_event_name(
            record.event,
            events.get(record.event_id),
            lang,
            linked_canonical_name=event_canonical_names.get(record.event_id),
        )
    return _summary(
        record,
        (black_name, white_name, displayed_event),
        sources.get(record.id, []),
        round_lang or lang,
        rank_snapshots=rank_snapshots,
    )


def _summary(record, names, sources, round_lang, *, rank_snapshots=None):
    """Assemble approved names with current game scalars and bounded rank data."""
    summary = KifuAlbumSummary.model_validate(record)
    black = parse_player(record.player_black, record.black_rank)
    white = parse_player(record.player_white, record.white_rank)
    return summary.model_copy(
        update={
            "display_player_black": names[0],
            "display_player_white": names[1],
            **_rank_displays(record, black, white, rank_snapshots or {}),
            "display_event": names[2],
            "display_round_name": display_round_name(record.round_name, round_lang),
            "sources": sources,
        }
    )


def _display_duplicate(db, album_id):
    from katrain.web.kifu.catalog_standardization import verified_display_duplicate

    try:
        return verified_display_duplicate(db.connection(), album_id)
    except ValueError:
        return None


def _rank_displays(record, black, white, snapshots):
    """Use exact-bound overlays; fallback preserves the known source convention."""
    from katrain.web.kifu.source_rank_normalization import (
        SNAPSHOT_VERSION,
        normalize_source_rank,
        trusted_source_link,
        validate_source_snapshot,
    )

    album = {
        key: getattr(record, key, None)
        for key in (
            "id",
            "source_path",
            "sgf_content",
            "black_rank",
            "white_rank",
            "black_player_id",
            "white_player_id",
            "player_black",
            "player_white",
            "date_played",
        )
    }
    source_links = snapshots.get((record.id, "sources"), [])
    source = trusted_source_link(album, source_links)
    values = {}
    sgf_sha256 = None
    for side, parsed in (("black", black), ("white", white)):
        raw = getattr(record, f"{side}_rank")
        decision = normalize_source_rank(
            raw or parsed.display_rank, source_key=source["source_key"] if source else None
        )
        fallback = decision["display_rank"] if decision else parsed.display_rank
        rendered = display_rank_for_game_slot(None, fallback)
        if raw:
            rendered["rank_origin"] = "source"
        row = snapshots.get((record.id, side))
        if row is not None:
            try:
                snapshot = row["snapshot"]
                if snapshot.get("policy_version") == "source-dated-rank-as-of-v1":
                    from katrain.kifu_ingest.source_dated_ranks import validate_snapshot

                    validate_snapshot(snapshot)
                    ref = snapshot["source_ref"]
                    owner = snapshots.get((record.id, "owners"), {})
                    canonical = owner.get(f"{side}_canonical")
                    expected_row = {
                        key: row[key]
                        for key in (
                            "id",
                            "album_id",
                            "side",
                            "rank_fact_id",
                            "snapshot",
                            "snapshot_sha256",
                            "publication_key",
                            "native_batch_id",
                        )
                    }
                    if (
                        row.get("_batch_status") == "applied"
                        and row.get("_batch_publication_format") == "kifu-incremental-manifest-v2"
                        and row.get("_batch_manifest_sha256") == row.get("_batch_sha256")
                        and row.get("_batch_publication_key") == row["publication_key"]
                        and row.get("_journal_after") == expected_row
                        and row["album_id"] == record.id
                        and row["side"] == side
                        and row["snapshot_sha256"] == snapshot["content_sha256"]
                        and (snapshot["rank_fact_sha256"] is None) == (row["rank_fact_id"] is None)
                        and source is not None
                        and ref
                        == {
                            "source_key": source["source_key"],
                            "source_item_id": source["origin_path"]
                            .removeprefix(f"data/kifu-album/{source['source_key']}/")
                            .removesuffix(".sgf"),
                            "sgf_sha256": hashlib.sha256(record.sgf_content.encode()).hexdigest(),
                            "slot": side,
                        }
                        and record.source_path == f"data/kifu-album/{ref['source_key']}/{ref['source_item_id']}.sgf"
                        and snapshot["player_ref"]
                        == ({"canonical_name": canonical} if album[f"{side}_player_id"] else None)
                        and (album[f"{side}_player_id"] is None or canonical is not None)
                        and snapshot["raw_rank"] == (raw or "")
                    ):
                        rendered = display_rank_for_game_slot(snapshot)
                elif snapshot.get("version") == "kifu-rank-snapshot-v3":
                    from katrain.web.kifu.historical_ranks import validate_rank_decision, validate_rank_source_metadata

                    validate_rank_decision(snapshot)
                    original = validate_rank_source_metadata(album)
                    owner = snapshots.get((record.id, "owners"), {})
                    player_id = album[f"{side}_player_id"]
                    canonical = owner.get(f"{side}_canonical")
                    journal = row.get("_journal_after")
                    expected_row = {
                        key: row[key]
                        for key in (
                            "id",
                            "album_id",
                            "side",
                            "rank_fact_id",
                            "snapshot",
                            "snapshot_sha256",
                            "publication_key",
                            "native_batch_id",
                        )
                    }
                    authority = row.get("_batch_manifest_sha256") == row.get("_batch_sha256") and (
                        (
                            row.get("_batch_publication_format") == "kifu-incremental-manifest-v2"
                            and row.get("_batch_artifact_format") != "kifu-numadate-canonical-correction-v1"
                            and row.get("_batch_publication_key") == row["publication_key"]
                        )
                        or (
                            row.get("_batch_artifact_format") == "kifu-historical-rank-repair-v1"
                            and row["publication_key"] == "historical-rank:" + (row.get("_batch_sha256") or "")
                        )
                        or (
                            row.get("_batch_artifact_format") == "kifu-numadate-canonical-correction-v1"
                            and row["publication_key"] == "canonical-correction:" + (row.get("_batch_sha256") or "")
                            and row.get("_canonical_correction_verified")
                            == {
                                "row_id": row["id"],
                                "album_id": row["album_id"],
                                "side": row["side"],
                                "snapshot_sha256": row["snapshot_sha256"],
                                "batch_id": row["native_batch_id"],
                                "batch_sha256": row.get("_batch_sha256"),
                            }
                        )
                    )
                    if (
                        authority
                        and row.get("_batch_status") == "applied"
                        and journal == expected_row
                        and row["album_id"] == record.id
                        and row["side"] == side
                        and row["rank_fact_id"] is None
                        and row["snapshot_sha256"] == snapshot["content_sha256"]
                        and source is not None
                        and snapshot["source_ref"]
                        == {
                            "source_key": source["source_key"],
                            "origin_path": source["origin_path"],
                            "slot": side,
                            "sgf_sha256": hashlib.sha256(record.sgf_content.encode()).hexdigest(),
                        }
                        and snapshot["player_ref"] == ({"canonical_name": canonical} if player_id is not None else None)
                        and (player_id is None or canonical is not None)
                        and snapshot["raw_rank"] == (raw or "")
                        and snapshot["raw_name"] == album[f"player_{side}"]
                        and snapshot["target_date"] == original["target_date"]
                    ):
                        rendered = display_rank_for_game_slot(snapshot)
                elif snapshot.get("version") == SNAPSHOT_VERSION:
                    validate_source_snapshot(snapshot, album=album, side=side, source_links=source_links)
                    journal = row.get("_journal_after") or {}
                    if (
                        row["album_id"] == record.id
                        and row["side"] == side
                        and row["snapshot_sha256"] == snapshot["content_sha256"]
                        and row["rank_fact_id"] is None
                        and row.get("_batch_status") == "applied"
                        and row["publication_key"] == "source-rank:" + (row.get("_batch_sha256") or "")
                        and journal.get("snapshot") == snapshot
                        and journal.get("id") == row["id"]
                        and journal.get("publication_key") == row["publication_key"]
                        and journal.get("native_batch_id") == row["native_batch_id"]
                    ):
                        rendered = {
                            "rank": snapshot["display_rank"],
                            "rank_origin": "source",
                            "rank_source": {
                                "policy_version": snapshot["policy_version"],
                                "snapshot_sha256": snapshot["content_sha256"],
                                "rank_system": snapshot["rank_system"],
                                "source_ref": snapshot["source_ref"],
                                "source_kind": snapshot["evidence"]["kind"],
                            },
                        }
                else:
                    # Keep historical v1 numeric native receipt validation unchanged.
                    ref = snapshot["source_ref"]
                    if sgf_sha256 is None:
                        sgf_sha256 = hashlib.sha256(record.sgf_content.encode("utf-8")).hexdigest()
                    if (
                        row["album_id"] == record.id
                        and row["side"] == side
                        and row["snapshot_sha256"] == snapshot["content_sha256"]
                        and ref["slot"] == side
                        and ref["sgf_sha256"] == sgf_sha256
                        and record.source_path == f"data/kifu-album/{ref['source_key']}/{ref['source_item_id']}.sgf"
                        and snapshot["raw_rank"] == (raw or parsed.display_rank or "")
                    ):
                        rendered = display_rank_for_game_slot(snapshot, parsed.display_rank)
            except (ValueError, TypeError, KeyError, AttributeError):
                pass
        values.update(
            {
                f"display_{side}_rank": rendered["rank"],
                f"{side}_rank_origin": rendered["rank_origin"],
                f"{side}_rank_source": rendered["rank_source"],
            }
        )
    return values
