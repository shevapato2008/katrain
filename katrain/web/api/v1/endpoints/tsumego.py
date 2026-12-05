"""Tsumego API endpoints."""

import logging
import time
from typing import Optional, List, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy import func
from sqlalchemy.orm import Session
from pydantic import BaseModel

from katrain.web.core.box_sso import emit_companion_internal_event
from katrain.web.core.db import get_db
from katrain.web.core.models_db import TsumegoProblem, UserTsumegoProgress
from katrain.web.core.tsumego_progress_repo import merge_tsumego_progress
from katrain.web.core.repository import RemoteServiceUnavailableError
from katrain.web.api.v1.endpoints.auth import get_current_user, get_current_user_optional, require_writable_user
from katrain.web.models import User

logger = logging.getLogger(__name__)

router = APIRouter()


# Response models
class LevelInfo(BaseModel):
    level: str
    categories: dict[str, int]  # category -> count
    total: int


class CategoryInfo(BaseModel):
    category: str
    name: str
    count: int


class ProblemListItem(BaseModel):
    """Slim model for list views — no initialBlack/initialWhite."""

    id: str
    category: str
    hint: str


class ProblemListResponse(BaseModel):
    """Paginated list response."""

    items: List[ProblemListItem]
    total: int
    page: int
    page_size: int


class ProblemSummary(BaseModel):
    id: str
    level: str
    category: str
    hint: str
    initialBlack: List[str]
    initialWhite: List[str]


class ProblemDetail(BaseModel):
    id: str
    level: str
    category: str
    hint: str
    boardSize: int
    initialBlack: List[str]
    initialWhite: List[str]
    sgfContent: str
    board_variant: Optional[dict] = None


class ProgressData(BaseModel):
    problemId: str
    completed: bool
    attempts: int
    firstCompletedAt: Optional[str] = None
    lastAttemptAt: Optional[str] = None
    lastDuration: Optional[int] = None


class ProgressUpdate(BaseModel):
    completed: bool
    attempts: int
    lastDuration: Optional[int] = None


async def _board_read(call):
    """盒上题库读取(N9):连不上云端 ⇒ 503;云端自己回 4xx ⇒ 同一个状态码。**不许折成空列表或 404。**"""
    try:
        return await call()
    except RemoteServiceUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        raise HTTPException(status_code=status, detail=f"Cloud tsumego service returned {status}") from exc


# 盒上 `GET /progress` 这一份是谁给的(T1 错题页;Codex 对抗审查第 2 轮 #2)。
# 三档词沿用 `growth.py` / `repository.user_games_list` 的 `authority`:`cloud` = 云端读成功;
# `local_cache` = 离线或云端读失败、退回本机缓存。服务端模式(`this_node`)**不带这个头**,响应一行不变。
# 为什么走响应头不走字段:响应体是「题号 → 进度」的 map,塞一个 `authority` 进去就成了一道叫 authority 的题。
# 为什么必须说:退回本机缓存时仍是 **200**,而在线写成功不落本机缓存 ⇒ 那份常常是 `{}` ——
# 不说的话前端把「没读到」当成「一道没错」。
# ⚠️ 前端 `katrain/web/ui/src/api/tsumegoApi.ts` 的 `PROGRESS_AUTHORITY_HEADER` 写的是同一个字面量,改一边必须改另一边。
PROGRESS_AUTHORITY_HEADER = "X-Data-Authority"


def level_sort_key(level: str) -> tuple:
    """Sort levels: 15K, 14K, ..., 1K, 1D, 2D, ..., 7D (weakest to strongest)."""
    level = level.upper()
    if level.endswith("K"):
        # Kyu levels: higher number = weaker = comes first
        return (0, -int(level[:-1]))
    elif level.endswith("D"):
        # Dan levels: lower number = weaker = comes first
        return (1, int(level[:-1]))
    return (2, 0)


@router.get("/levels", response_model=List[LevelInfo])
async def get_levels(request: Request, db: Session = Depends(get_db)):
    """Get all available difficulty levels with category counts."""
    # Board mode: delegate to repository dispatcher (online → remote; cloud unreachable → 503, see _board_read)
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        return await _board_read(dispatcher.tsumego_get_levels)

    rows = (
        db.query(
            TsumegoProblem.level,
            TsumegoProblem.category,
            func.count(TsumegoProblem.id),
        )
        .group_by(TsumegoProblem.level, TsumegoProblem.category)
        .all()
    )

    # Aggregate into {level: {category: count}}
    levels: dict[str, dict[str, int]] = {}
    for level, category, count in rows:
        levels.setdefault(level, {})[category] = count

    result = []
    for level, categories in sorted(levels.items(), key=lambda x: level_sort_key(x[0])):
        result.append(
            LevelInfo(
                level=level,
                categories=categories,
                total=sum(categories.values()),
            )
        )
    return result


@router.get("/levels/{level}/categories", response_model=List[CategoryInfo])
async def get_categories(request: Request, level: str, db: Session = Depends(get_db)):
    """Get categories for a specific difficulty level."""
    # Board mode: categories are included in levels response from remote
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        levels = await _board_read(dispatcher.tsumego_get_levels)
        for lvl in levels:
            if lvl.get("level", "").lower() == level.lower():
                cats = lvl.get("categories", {})
                category_names = {"life-death": "死活题", "tesuji": "手筋题", "endgame": "官子题"}
                return [
                    CategoryInfo(category=cat, name=category_names.get(cat, cat), count=cnt)
                    for cat, cnt in cats.items()
                ]
        raise HTTPException(status_code=404, detail=f"Level {level} not found")

    level = level.lower()

    rows = (
        db.query(
            TsumegoProblem.category,
            func.count(TsumegoProblem.id),
        )
        .filter(TsumegoProblem.level == level)
        .group_by(TsumegoProblem.category)
        .all()
    )

    if not rows:
        raise HTTPException(status_code=404, detail=f"Level {level} not found")

    category_names = {
        "life-death": "死活题",
        "tesuji": "手筋题",
        "endgame": "官子题",
    }

    return [
        CategoryInfo(
            category=cat,
            name=category_names.get(cat, cat),
            count=count,
        )
        for cat, count in rows
    ]


@router.get("/levels/{level}/problems", response_model=ProblemListResponse)
async def get_all_problems(
    request: Request,
    level: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Get problems for a level with pagination (slim response for list views)."""
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        return await _board_read(lambda: dispatcher.tsumego_get_all_problems(level, page, page_size))

    level = level.lower()

    query = db.query(TsumegoProblem).filter(TsumegoProblem.level == level)
    total = query.count()

    if total == 0:
        raise HTTPException(status_code=404, detail=f"Level {level} not found")

    problems = (
        query.order_by(TsumegoProblem.category, TsumegoProblem.id).offset((page - 1) * page_size).limit(page_size).all()
    )

    return ProblemListResponse(
        items=[ProblemListItem(id=p.id, category=p.category, hint=p.hint) for p in problems],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/levels/{level}/categories/{category}", response_model=List[ProblemSummary])
async def get_problems(
    request: Request,
    level: str,
    category: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=1000),
    db: Session = Depends(get_db),
):
    """Get problems for a level/category with pagination."""
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        return await _board_read(lambda: dispatcher.tsumego_get_problems(level, category, offset, limit))

    level = level.lower()

    problems = (
        db.query(TsumegoProblem)
        .filter(TsumegoProblem.level == level, TsumegoProblem.category == category)
        .order_by(TsumegoProblem.id)
        .offset(offset)
        .limit(limit)
        .all()
    )

    if not problems and offset == 0:
        # Check if level/category exist at all
        exists = (
            db.query(TsumegoProblem.id)
            .filter(TsumegoProblem.level == level, TsumegoProblem.category == category)
            .first()
        )
        if not exists:
            raise HTTPException(status_code=404, detail=f"Level {level} / category {category} not found")

    return [
        ProblemSummary(
            id=p.id,
            level=p.level,
            category=p.category,
            hint=p.hint,
            initialBlack=p.initial_black or [],
            initialWhite=p.initial_white or [],
        )
        for p in problems
    ]


@router.get("/problems/{problem_id}", response_model=ProblemDetail, response_model_exclude_unset=True)
async def get_problem(
    request: Request,
    problem_id: str,
    db: Session = Depends(get_db),
    board_variant: Optional[Literal["kiosk19"]] = None,
):
    """Get full problem details including SGF content."""
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        result = await _board_read(lambda: dispatcher.tsumego_get_problem(problem_id))
        if not result:
            raise HTTPException(status_code=404, detail=f"Problem {problem_id} not found")
        if board_variant == "kiosk19":
            from katrain.web.content.board_variants import adapt_tsumego_detail

            return adapt_tsumego_detail(result)
        return result

    problem = db.query(TsumegoProblem).filter(TsumegoProblem.id == problem_id).first()
    if not problem:
        raise HTTPException(status_code=404, detail=f"Problem {problem_id} not found")

    result = ProblemDetail(
        id=problem.id,
        level=problem.level,
        category=problem.category,
        hint=problem.hint,
        boardSize=problem.board_size,
        initialBlack=problem.initial_black or [],
        initialWhite=problem.initial_white or [],
        sgfContent=problem.sgf_content or "",
    )
    if board_variant == "kiosk19":
        from katrain.web.content.board_variants import adapt_tsumego_detail

        return adapt_tsumego_detail(result.model_dump(exclude_unset=True))
    return result


@router.get("/progress", response_model=dict[str, ProgressData])
async def get_progress(
    request: Request,
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Get current user's progress on all problems."""
    # Board mode: online → remote; offline → local SQLite cache.
    # 两条路都是 200,只有响应头说得清是哪一份(见 PROGRESS_AUTHORITY_HEADER)。服务端模式不带。
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        if not dispatcher.is_online:
            response.headers[PROGRESS_AUTHORITY_HEADER] = "local_cache"
            return await dispatcher.tsumego_get_progress_local(current_user.id)
        if not dispatcher.cloud_session_is(current_user.id):
            # 盒子是共用设备:云端会话属于最后登录的那个人。不是这个人就读本机那份 ——
            # 「累计已解题」那一格宁可少几道(本机缓存),也不能显示别人解的题。
            logger.info("tsumego get_progress: cloud session is another user, serving local cache")
            response.headers[PROGRESS_AUTHORITY_HEADER] = "local_cache"
            return await dispatcher.tsumego_get_progress_local(current_user.id)
        try:
            remote = await dispatcher.remote_tsumego.get_progress()
        except httpx.HTTPError as e:
            # Online check passed but the read failed mid-request — serve the local cache
            # instead of 500ing, mirroring the write path's resilience.
            logger.warning("tsumego get_progress remote failed, falling back to local cache: %s", e)
            response.headers[PROGRESS_AUTHORITY_HEADER] = "local_cache"
            return await dispatcher.tsumego_get_progress_local(current_user.id)
        response.headers[PROGRESS_AUTHORITY_HEADER] = "cloud"
        return remote

    progress_list = db.query(UserTsumegoProgress).filter(UserTsumegoProgress.user_id == current_user.id).all()

    result = {}
    for p in progress_list:
        result[p.problem_id] = ProgressData(
            problemId=p.problem_id,
            completed=p.completed,
            attempts=p.attempts,
            firstCompletedAt=p.first_completed_at.isoformat() if p.first_completed_at else None,
            lastAttemptAt=p.last_attempt_at.isoformat() if p.last_attempt_at else None,
            lastDuration=p.last_duration,
        )
    return result


@router.post("/progress/{problem_id}")
async def update_progress(
    request: Request,
    problem_id: str,
    data: ProgressUpdate,
    current_user: User = Depends(require_writable_user),
    db: Session = Depends(get_db),
):
    """Update user's progress on a specific problem."""
    # Board mode: online → remote; offline → local write + sync-queue enqueue
    dispatcher = getattr(request.app.state, "repository_dispatcher", None)
    if dispatcher is not None:
        result = await dispatcher.tsumego_update_progress(current_user.id, problem_id, data.model_dump())
        if data.completed:
            await emit_companion_internal_event(
                request.app,
                "/api/internal/report-event",
                {
                    "kind": "tsumego_completed",
                    "problem_id": problem_id,
                    "user_id": current_user.id,
                    "completed": True,
                    "attempts": data.attempts,
                    "last_duration": data.lastDuration,
                    "completed_at": time.time(),
                },
            )
        return result

    # Verify problem exists
    problem = db.query(TsumegoProblem).filter(TsumegoProblem.id == problem_id).first()
    if not problem:
        raise HTTPException(status_code=404, detail=f"Problem {problem_id} not found")

    progress = (
        db.query(UserTsumegoProgress)
        .filter(UserTsumegoProgress.user_id == current_user.id, UserTsumegoProgress.problem_id == problem_id)
        .first()
    )

    # Field-level merge rules live in core.tsumego_progress_repo so the local
    # offline repo and this direct-DB path stay in lockstep.
    existing = None
    if progress:
        existing = {
            "completed": progress.completed,
            "attempts": progress.attempts,
            "last_duration": progress.last_duration,
            "first_completed_at": progress.first_completed_at,
            "last_attempt_at": progress.last_attempt_at,
        }
    merged = merge_tsumego_progress(existing, data.model_dump())

    if progress:
        progress.completed = merged["completed"]
        progress.attempts = merged["attempts"]
        progress.last_duration = merged["last_duration"]
        progress.first_completed_at = merged["first_completed_at"]
        progress.last_attempt_at = merged["last_attempt_at"]
    else:
        progress = UserTsumegoProgress(
            user_id=current_user.id,
            problem_id=problem_id,
            completed=merged["completed"],
            attempts=merged["attempts"],
            last_duration=merged["last_duration"],
            first_completed_at=merged["first_completed_at"],
            last_attempt_at=merged["last_attempt_at"],
        )
        db.add(progress)

    db.commit()
    if data.completed:
        await emit_companion_internal_event(
            request.app,
            "/api/internal/report-event",
            {
                "kind": "tsumego_completed",
                "problem_id": problem_id,
                "user_id": current_user.id,
                "completed": True,
                "attempts": data.attempts,
                "last_duration": data.lastDuration,
                "completed_at": time.time(),
            },
        )
    return {"success": True}
