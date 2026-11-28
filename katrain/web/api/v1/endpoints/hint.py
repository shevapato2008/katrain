"""Screen analysis and authorized physical hint display for Kiosk."""

import hashlib
import logging
import math
from types import SimpleNamespace
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from katrain.web.api.v1.endpoints import kifu, paid_analysis, reports, user_games
from katrain.web.api.v1.endpoints.auth import get_current_user
from katrain.web.api.v1.endpoints.ranked_hints import (
    HintLease,
    LiveHintLease,
    begin_hint,
    capture_live_position,
    deliver_hint,
    matching_hint_geometry,
    release_hint,
)
from katrain.web.core.candidate_recommendation import recommendation_shares
from katrain.web.core.db import get_db
from katrain.web.core.hint_gate import DefaultHintGate
from katrain.web.core.paid_analysis import locked_session_position_sgf, require_legacy_analysis
from katrain.web.core.physical_play import PhysicalPlayConfig
from katrain.web.core.ranked_hint_ingress import parse_candidate, ranked_points
from katrain.web.core.ranked_session_guard import guard_user_has_no_pending_ranked_game, temporary_analysis_lease
from katrain.web.models import User

router = APIRouter()
logger = logging.getLogger(__name__)


class HintRequest(BaseModel):
    session_id: str
    top_n: Optional[int] = Field(default=None, ge=1, le=10)
    lamps: LiveHintLease | None = None


class PaidHintSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["paid"]
    session_id: str = Field(min_length=1, max_length=128)
    position_key: str = Field(pattern=r"^[a-f0-9]{64}$")
    operation_id: str = Field(pattern=r"^[0-9]{1,18}$")
    lease: LiveHintLease


class ReportHintSource(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["personal", "professional"]
    report_id: int = Field(strict=True, gt=0)
    move_number: int = Field(strict=True, ge=0)
    lease: HintLease


HintShowRequest = Annotated[PaidHintSource | ReportHintSource, Field(discriminator="kind")]


def _build_payload_from_game(game, max_visits: int) -> dict:
    """KataGo analysis payload for the current position — mirrors KaTrain's own
    query builder (BaseEngine.request_analysis, katrain/core/engine.py:123-190,
    review Codex I2): moves AND placements are collected from EVERY node on the
    path (setup stones can appear mid-tree), AE/clear_placements is unsupported
    (KaTrain's builder refuses such positions too), and initialPlayer matters
    for handicap games (White moves first)."""
    nodes = game.current_node.nodes_from_root
    moves = [m for node in nodes for m in node.moves]
    initial_stones = [m for node in nodes for m in node.placements]
    if any(node.clear_placements for node in nodes):
        raise ValueError("unsupported position: AE (clear placements) in game path")
    size_x, size_y = game.board_size
    return {
        "rules": game.current_node.ruleset or "chinese",
        "komi": game.komi,
        "boardXSize": size_x,
        "boardYSize": size_y,
        "analyzeTurns": [len(moves)],
        "maxVisits": max_visits,
        "includeOwnership": False,
        "includePolicy": False,
        "overrideSettings": {"reportAnalysisWinratesAs": "BLACK"},
        "initialStones": [[m.player, m.gtp()] for m in initial_stones],
        "initialPlayer": game.current_node.initial_player,
        "moves": [[m.player, m.gtp()] for m in moves],
    }


def _finite_metric(value):
    return value if type(value) in (int, float) and math.isfinite(value) else None


@router.post("")
async def request_hint(request: Request, body: HintRequest, current_user: User = Depends(get_current_user)):
    require_legacy_analysis(user=current_user, app=request.app)
    guard_user_has_no_pending_ranked_game(request.app, current_user, "hint")
    manager = request.app.state.session_manager
    try:
        session = manager.get_session(body.session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found")

    katrain = session.katrain
    game_type = getattr(katrain, "game_type", "free")
    # D3 double gate: analysis_allowed (anti-cheat chokepoint semantics) AND free-only scene.
    if not getattr(katrain, "analysis_allowed", True) or game_type != "free":
        raise HTTPException(status_code=403, detail="hint not allowed in this game")

    config: PhysicalPlayConfig = getattr(request.app.state, "physical_play_config", None) or PhysicalPlayConfig()
    gate = getattr(request.app.state, "hint_gate", None) or DefaultHintGate(config.hint_engine)
    try:
        with session.lock, katrain.ai_ladder_commit_lock:
            locked_session_position_sgf(session, current_user)
            position = (
                capture_live_position(request.app.state, body.session_id, session, body.lamps) if body.lamps else None
            )
            payload = _build_payload_from_game(katrain.game, config.hint_max_visits)
            occupied = {stone.coords for stone in getattr(katrain.game, "stones", ())}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    router_instance = getattr(request.app.state, "router", None)
    if router_instance is None:
        raise HTTPException(status_code=503, detail="engine not available")

    intent = None
    if position is not None and position.binding is not None:
        intent = begin_hint(request, current_user, body.lamps, ("live", body.session_id, body.lamps.game_id))
    decision = gate.check(game_type=game_type, user_id=getattr(session, "user_id", None))
    if not decision.allowed:
        raise HTTPException(status_code=403, detail=decision.reason)
    payload["is_analysis"] = decision.engine == "cloud"  # RequestRouter: cloud-preferred routing
    try:
        with temporary_analysis_lease(request.app, current_user, body.session_id, "hint", "hint"):
            result = await router_instance.route(payload)
            top_n = min(body.top_n or 7, 7) if body.lamps else (body.top_n or config.hint_top_n)
            width, height = payload["boardXSize"], payload["boardYSize"]
            ranked = sorted(
                result.get("moveInfos", []),
                key=lambda move: move["order"] if type(move.get("order")) is int else math.inf,
            )
            moves = []
            for info, recommendation in zip(ranked, recommendation_shares(ranked)):
                if len(moves) >= top_n:
                    break
                gtp = info.get("move")
                coords = parse_candidate(gtp, width, height)
                if coords is None or coords in occupied:
                    continue
                x, y = coords
                occupied.add((x, y))
                moves.append(
                    {
                        "gtp": gtp.upper(),
                        "coords": [x, y],
                        "vision_rc": [height - 1 - y, x],
                        "winrate": _finite_metric(info.get("winrate")),
                        "score_lead": _finite_metric(info.get("scoreLead")),
                        "visits": _finite_metric(info.get("visits")),
                        "recommendation": recommendation,
                    }
                )

            shown = await deliver_hint(
                request,
                intent,
                [tuple(move["vision_rc"]) for move in moves],
                lambda: position.is_current(request.app.state),
            )
    except HTTPException:
        gate.settle(decision.charge_ref, success=False)
        raise
    except Exception as e:
        gate.settle(decision.charge_ref, success=False)
        raise HTTPException(status_code=502, detail=str(e))
    gate.settle(decision.charge_ref, success=True)
    return {
        "moves": moves,
        "engine": result.get("engine", decision.engine),
        "timeout_s": config.hint_timeout_s,
        "physical_lamps": shown,
    }


def _saved_position(sgf, move_number):
    from katrain.core.game import BaseGame, KaTrainSGF

    try:
        game = BaseGame(SimpleNamespace(config=lambda _: "chinese"), move_tree=KaTrainSGF.parse_sgf(sgf))
        node = game.root
        moves_seen = len(node.moves)
        # Keep contiguous setup nodes in the same analyzed position.
        while node.children and moves_seen + len(node.children[0].moves) <= move_number:
            node = node.children[0]
            moves_seen += len(node.moves)
        if moves_seen == move_number:
            game.set_current_node(node)
            return game.board_size, {stone.coords for stone in game.stones}
    except Exception:
        logger.warning("Could not reconstruct the saved position for physical hints", exc_info=True)
    raise HTTPException(status_code=409, detail="Saved report position unavailable")


async def _paid_hint(request, source, user, db):
    state = request.app.state
    try:
        session = state.session_manager.get_session(source.session_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Session not found") from None
    with session.lock, session.katrain.ai_ladder_commit_lock:
        if getattr(session, "mode", "play") != "play":
            raise HTTPException(status_code=403, detail="Physical paid hints require a play session")
        locked_session_position_sgf(session, user, profile="normal", expected_position_key=source.position_key)
        position = capture_live_position(state, source.session_id, session, source.lease)
    if position.binding is None:
        return False
    intent = begin_hint(request, user, source.lease, ("live", source.session_id, source.lease.game_id))
    if intent is None:
        return False
    receipt = await paid_analysis.get_position(source.operation_id, request, Response(), user, db)
    if (
        receipt.get("state") != "succeeded"
        or receipt.get("profile") != "normal"
        or receipt.get("fingerprint") != source.position_key
    ):
        raise HTTPException(status_code=409, detail="Paid result unavailable for this position")
    moves = (receipt.get("result") or {}).get("moves", [])
    points = ranked_points(
        (parse_candidate(move.get("move"), *position.size) for move in moves),
        size=position.size,
        occupied=position.occupied,
    )
    guard_user_has_no_pending_ranked_game(request.app, user, "physical hint")
    return await deliver_hint(request, intent, points, lambda: position.is_current(state))


async def _report_hint(request, source, user, db, report_db):
    state = request.app.state
    geometry = getattr(state, "geometry", None)

    def board_available():
        calibration = getattr(state, "geometry_calibration", None)
        return state.geometry is geometry and (calibration is None or not calibration.board_operation_in_progress())

    if geometry is None or not board_available():
        return False
    intent = begin_hint(request, user, source.lease, (source.kind, source.report_id))
    if intent is None:
        return False
    if source.kind == "personal":
        result = await reports.get_report_status(source.report_id, request, user, report_db)
        if result["status"] != "completed":
            return False
        game = await user_games.get_user_game(request, result["user_game_id"], user)
        moves = await reports.get_report_moves(source.report_id, request, user, report_db)
    else:
        result = await kifu.get_kifu_analysis(request, source.report_id, db)
        if result["status"] != "completed" or not result["parameters_valid"]:
            return False
        game = await kifu.get_kifu_album(request, source.report_id, db=db)
        moves = result["moves"]
        if hashlib.sha256(game["sgf_content"].encode("utf-8")).hexdigest() != result["sgf_sha256"]:
            return False
    # Both report pages keep the last usable row when older data contains a duplicate.
    move = next(
        (
            row
            for row in reversed(moves)
            if row["move_number"] == source.move_number
            and row.get("winrate") is not None
            and row.get("score_lead") is not None
        ),
        None,
    )
    if not move or not move["top_moves"]:
        return False
    size, occupied = _saved_position(game["sgf_content"], source.move_number)
    if not matching_hint_geometry(geometry, size):
        return False
    points = ranked_points(
        (parse_candidate(candidate.get("move"), *size) for candidate in move["top_moves"]), size=size, occupied=occupied
    )
    guard_user_has_no_pending_ranked_game(request.app, user, "report analysis")
    return await deliver_hint(request, intent, points, board_available, report=True)


@router.post("/show")
async def show_hint_lamps(
    request: Request,
    body: HintShowRequest,
    current_user: User = Depends(get_current_user),
    db=Depends(get_db),
    report_db=Depends(reports.get_report_db),
):
    guard_user_has_no_pending_ranked_game(request.app, current_user, "physical hint")
    if isinstance(body, PaidHintSource):
        shown = await _paid_hint(request, body, current_user, db)
    else:
        shown = await _report_hint(request, body, current_user, db, report_db)
    return {"ok": True, "physical_lamps": shown}


class EmptyHintDismiss(BaseModel):
    model_config = ConfigDict(extra="forbid")


@router.post("/dismiss")
async def dismiss_hint(
    request: Request,
    body: HintLease | EmptyHintDismiss | None = None,
    current_user: User = Depends(get_current_user),
):
    # A pre-upgrade client may still send an empty body.
    released = await release_hint(request, current_user, body) if isinstance(body, HintLease) else False
    return {"ok": True, "physical_lamps": released}
