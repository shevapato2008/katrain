"""API endpoints for personal game library (user_games) and analysis data."""

import json
from typing import Literal, Optional, List
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from katrain.web.models import User
from katrain.web.api.v1.endpoints.auth import get_current_user, require_writable_user
from katrain.web.api.v1.endpoints.reports import _dispatch_remote_only
from katrain.web.core.user_game_repo import (
    ProtectedLibraryGameError,
    ProtectedRankedGameError,
    ReservedAiLadderGameIdError,
    ActiveReportGameError,
    ProtectedReportAnalysisError,
    ProtectedReportGameError,
    UserGameOwnershipConflictError,
)
from katrain.web.core.ranked_session_guard import guard_ai_ladder_ranked_session, guard_user_has_no_pending_ranked_game

router = APIRouter()


# ── Request/Response Models ──


class UserGameCreate(BaseModel):
    id: Optional[str] = None  # Client-provided UUID for idempotent creation (board sync)
    sgf_content: str
    source: str  # play_ai / play_human / import / research
    title: Optional[str] = None
    player_black: Optional[str] = None
    player_white: Optional[str] = None
    black_rank: Optional[str] = None
    white_rank: Optional[str] = None
    result: Optional[str] = None
    board_size: int = 19
    rules: str = "chinese"
    komi: float = 7.5
    move_count: int = 0
    category: str = "game"  # game / position
    game_type: Optional[str] = None
    platform: Optional[Literal["golaxy", "ogs", "fox"]] = None
    # 这个用户坐哪一方。盒子上的局就是 POST 到云端这里写进去的 —— 模型里没有这一格的话,
    # pydantic 会**静默丢掉**它,云端那行永远是 NULL。算不出(面对面 / 导入)就不传。
    user_color: Optional[Literal["B", "W"]] = None
    origin_device_id: Optional[str] = None
    event: Optional[str] = None
    round_name: Optional[str] = None
    game_date: Optional[str] = None


class UserGameUpdate(BaseModel):
    title: Optional[str] = None
    sgf_content: Optional[str] = None
    player_black: Optional[str] = None
    player_white: Optional[str] = None
    result: Optional[str] = None
    move_count: Optional[int] = None
    updated_at: Optional[str] = None  # For optimistic locking


# ── Endpoints ──


@router.get("/")
async def list_user_games(
    request: Request,
    page: int = 1,
    page_size: int = 20,
    category: Optional[str] = None,
    source: Optional[str] = None,
    sort: str = "created_at_desc",
    q: Optional[str] = None,
    current_user: User = Depends(get_current_user),
):
    # Board mode: route through dispatcher (online → remote, offline → local)
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        return await dispatcher.user_games_list(
            user_id=current_user.id,
            page=page,
            page_size=page_size,
            category=category,
            source=source,
            sort=sort,
            q=q,
        )

    # 没有 dispatcher = 这台机器就是权威(普通服务端 / 本机跑的 web UI)。
    # `authority` 这一格的口径和 `growth/summary` 那个完全一致,三档同名 ——
    # 屏上那句「本机 N 局 / 共 N 局」靠它才说得出真话。
    from katrain.web.core.db import run_sync_db

    repo = request.app.state.user_game_repo
    local = await run_sync_db(
        repo.list,
        user_id=current_user.id,
        page=page,
        page_size=page_size,
        category=category,
        source=source,
        sort=sort,
        q=q,
        target=repo,
    )
    return {
        **local,
        "authority": "this_node",
    }


@router.post("/")
async def create_user_game(
    request: Request,
    game_in: UserGameCreate,
    current_user: User = Depends(require_writable_user),
):
    if game_in.game_type == "ai_ladder_ranked":
        raise HTTPException(status_code=400, detail="Ranked AI games can only be recorded by the game server")

    from katrain.web.core.db import run_sync_db

    repo = request.app.state.user_game_repo
    if game_in.id and await run_sync_db(repo.is_ai_ladder_game_id_reserved, game_in.id, target=repo):
        raise HTTPException(status_code=409, detail="game_id is reserved for a pending ranked AI game")

    # Board mode: route through dispatcher (online → remote, offline → local + sync queue)
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        return await _dispatch_remote_only(
            lambda: dispatcher.user_games_create(user_id=current_user.id, data=game_in.model_dump())
        )

    try:
        return await run_sync_db(
            repo.create,
            user_id=current_user.id,
            sgf_content=game_in.sgf_content,
            source=game_in.source,
            game_id=game_in.id,
            title=game_in.title,
            player_black=game_in.player_black,
            player_white=game_in.player_white,
            black_rank=game_in.black_rank,
            white_rank=game_in.white_rank,
            result=game_in.result,
            board_size=game_in.board_size,
            rules=game_in.rules,
            komi=game_in.komi,
            move_count=game_in.move_count,
            category=game_in.category,
            game_type=game_in.game_type,
            platform=game_in.platform,
            user_color=game_in.user_color,
            origin_device_id=game_in.origin_device_id,
            event=game_in.event,
            game_date=game_in.game_date,
            target=repo,
        )
    except ProtectedReportGameError as exc:
        raise HTTPException(
            status_code=409, detail={"code": "report_bound_game_immutable", "message": str(exc)}
        ) from exc
    except UserGameOwnershipConflictError as exc:
        raise HTTPException(
            status_code=409, detail={"code": "user_game_identity_conflict", "message": str(exc)}
        ) from exc
    except ReservedAiLadderGameIdError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/{game_id}")
async def get_user_game(
    request: Request,
    game_id: str,
    current_user: User = Depends(get_current_user),
):
    # Board mode: route through dispatcher
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        game = await dispatcher.user_games_get(game_id, current_user.id)
        if not game:
            raise HTTPException(status_code=404, detail="Game not found")
        return game

    from katrain.web.core.db import run_sync_db

    repo = request.app.state.user_game_repo
    game = await run_sync_db(repo.get, game_id, current_user.id, target=repo)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    return game


@router.put("/{game_id}")
async def update_user_game(
    request: Request,
    game_id: str,
    game_in: UserGameUpdate,
    current_user: User = Depends(require_writable_user),
):
    from katrain.web.core.db import run_sync_db

    repo = request.app.state.user_game_repo
    try:
        game = await run_sync_db(
            repo.update,
            game_id,
            current_user.id,
            updated_at=game_in.updated_at,
            title=game_in.title,
            sgf_content=game_in.sgf_content,
            player_black=game_in.player_black,
            player_white=game_in.player_white,
            result=game_in.result,
            move_count=game_in.move_count,
            target=repo,
        )
    except ProtectedRankedGameError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ProtectedReportGameError as exc:
        raise HTTPException(
            status_code=409, detail={"code": "report_bound_game_immutable", "message": str(exc)}
        ) from exc
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")
    return game


@router.delete("/{game_id}")
async def delete_user_game(
    request: Request,
    game_id: str,
    current_user: User = Depends(require_writable_user),
):
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        return await _dispatch_remote_only(lambda: dispatcher.user_games_delete(game_id, current_user.id))

    from katrain.web.core.db import run_sync_db

    repo = request.app.state.user_game_repo
    try:
        deleted = await run_sync_db(repo.delete, game_id, current_user.id, target=repo)
    except ActiveReportGameError as exc:
        raise HTTPException(status_code=409, detail={"code": "report_in_progress", "message": str(exc)}) from exc
    except (ProtectedLibraryGameError, ProtectedRankedGameError) as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Game not found")
    return {"status": "deleted"}


# ── Analysis Data Endpoints ──


@router.get("/{game_id}/analysis")
async def get_analysis(
    request: Request,
    game_id: str,
    start_move: int = 0,
    limit: int = 400,
    current_user: User = Depends(get_current_user),
):
    from katrain.web.core.db import run_sync_db

    guard_user_has_no_pending_ranked_game(request.app, current_user, "saved analysis")
    # Verify ownership
    game_repo = request.app.state.user_game_repo
    game = await run_sync_db(game_repo.get, game_id, current_user.id, target=game_repo)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")

    analysis_repo = request.app.state.user_game_analysis_repo
    return await run_sync_db(
        analysis_repo.get_analysis, game_id, start_move=start_move, limit=limit, target=analysis_repo
    )


@router.get("/{game_id}/analysis/{move_number}")
async def get_move_analysis(
    request: Request,
    game_id: str,
    move_number: int,
    current_user: User = Depends(get_current_user),
):
    from katrain.web.core.db import run_sync_db

    guard_user_has_no_pending_ranked_game(request.app, current_user, "saved analysis")
    # Verify ownership
    game_repo = request.app.state.user_game_repo
    game = await run_sync_db(game_repo.get, game_id, current_user.id, target=game_repo)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")

    analysis_repo = request.app.state.user_game_analysis_repo
    record = await run_sync_db(analysis_repo.get_move_analysis, game_id, move_number, target=analysis_repo)
    if not record:
        raise HTTPException(status_code=404, detail="Analysis not found for this move")
    return record


# ── Save Analysis from Session ──


class SaveAnalysisRequest(BaseModel):
    session_id: str
    game_id: str


@router.post("/{game_id}/analysis/save")
async def save_analysis_from_session(
    request: Request,
    game_id: str,
    body: SaveAnalysisRequest,
    current_user: User = Depends(require_writable_user),
):
    """Extract analysis from an active research session and persist to user_game_analysis."""
    from katrain.web.core.db import run_sync_db

    guard_user_has_no_pending_ranked_game(request.app, current_user, "save session analysis")
    # Verify game ownership
    game_repo = request.app.state.user_game_repo
    game = await run_sync_db(game_repo.get, game_id, current_user.id, target=game_repo)
    if not game:
        raise HTTPException(status_code=404, detail="Game not found")

    # Get session and extract analysis
    manager = request.app.state.session_manager
    session = manager.get_session(body.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    guard_ai_ladder_ranked_session(session, "save-session-analysis")
    from katrain.web.core.paid_analysis import require_legacy_analysis

    require_legacy_analysis(app=request.app, runtime=session.katrain, user=current_user)

    with session.lock:
        analysis_data = session.katrain._do_extract_analysis()

    # Persist each node's analysis off the asyncio event loop
    analysis_repo = request.app.state.user_game_analysis_repo

    def _persist_analysis() -> int:
        with analysis_repo.session_factory() as db:
            analysis_repo.assert_generic_analysis_allowed(db, game_id)
        saved = 0
        for entry in analysis_data:
            if entry.get("status") != "complete":
                continue
            analysis_repo.upsert(
                game_id=game_id,
                move_number=entry["move_number"],
                status=entry.get("status"),
                winrate=entry.get("winrate"),
                score_lead=entry.get("score_lead"),
                visits=entry.get("visits"),
                top_moves=json.dumps(entry.get("top_moves")) if entry.get("top_moves") else None,
                ownership=json.dumps(entry.get("ownership")) if entry.get("ownership") else None,
                move=entry.get("move"),
                actual_player=entry.get("actual_player"),
                delta_score=entry.get("delta_score"),
                delta_winrate=entry.get("delta_winrate"),
                is_brilliant=entry.get("is_brilliant", False),
                is_mistake=entry.get("is_mistake", False),
                is_questionable=entry.get("is_questionable", False),
            )
            saved += 1
        return saved

    try:
        saved_count = await run_sync_db(_persist_analysis, target=analysis_repo)
    except ProtectedReportAnalysisError as exc:
        raise HTTPException(status_code=409, detail={"code": "analysis_requires_paid_report"}) from exc

    return {"game_id": game_id, "saved_moves": saved_count, "total_moves": len(analysis_data)}
