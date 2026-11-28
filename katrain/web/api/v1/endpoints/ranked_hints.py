"""Source authorization and position snapshots shared by physical hint entry points."""

import logging
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from katrain.web.core.box_sso import strict_box_sso_enabled
from katrain.web.core.ranked_hint_ingress import HintIntent, HintIntents

logger = logging.getLogger(__name__)


class HintLease(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: UUID
    revision: int = Field(strict=True, ge=1, le=9007199254740991)


class LiveHintLease(HintLease):
    game_id: str = Field(min_length=1, max_length=64)
    current_node_id: int = Field(strict=True, ge=1)


def hint_principal(request: Request, user):
    if user.id is None:
        raise HTTPException(status_code=403, detail="Box identity unavailable")
    if not strict_box_sso_enabled():
        return user.id
    box = request.app.state.box_sso
    if box.active_user_id != user.id or box.active_generation is None:
        raise HTTPException(status_code=403, detail="Box identity changed")
    return user.id, box.active_generation


def hint_identity_is_current(request, principal):
    box = getattr(request.app.state, "box_sso", None)
    if isinstance(principal, tuple):
        return box is not None and (box.active_user_id, box.active_generation) == principal
    return not strict_box_sso_enabled()


def hint_registry(app_state):
    registry = getattr(app_state, "hint_intents", None)
    if registry is None:
        registry = app_state.hint_intents = HintIntents()
    return registry


def hint_transport_allowed(request: Request) -> bool:
    # Physical actions require the local Kiosk origin on the box. Do not use
    # forwarded headers or accept ambient cross-origin identity credentials.
    client = request.client
    origin = request.headers.get("origin")
    if origin != f"{request.url.scheme}://{request.url.netloc}":
        return False
    if client is None or client.host not in {"127.0.0.1", "::1"}:
        return False
    return request.url.hostname in {"smartbox-ui.localhost", "localhost", "127.0.0.1", "::1"}


def matching_hint_geometry(geometry, size: tuple[int, int]) -> bool:
    width, height = size
    return getattr(getattr(geometry, "points", None), "shape", ()) == (height, width, 2)


@dataclass(frozen=True)
class LiveHintPosition:
    session_id: str
    session: object
    game: object
    node: object
    size: tuple[int, int]
    occupied: set[tuple[int, int]]
    expected_revision: int | None
    binding: object
    geometry: object

    def is_current(self, state) -> bool:
        vision = getattr(state, "vision", None)
        if (
            self.binding is None
            or vision is None
            or getattr(state, "geometry", None) is not self.geometry
            or not vision.source_is_current(self.binding)
            or vision.expected_revision != self.expected_revision
        ):
            return False
        try:
            session = state.session_manager.get_session(self.session_id)
        except KeyError:
            return False
        if session is not self.session:
            return False
        runtime = session.katrain
        with session.lock, runtime.ai_ladder_commit_lock:
            return (
                runtime.game is self.game
                and self.game.current_node is self.node
                and not self.game.end_result
                and runtime.analysis_allowed
            )


def capture_live_position(state, session_id, session, lease: LiveHintLease) -> LiveHintPosition:
    """Caller holds the session and runtime locks for the same analyzed snapshot."""
    runtime = session.katrain
    game = runtime.game
    node = game.current_node
    if game.game_id != lease.game_id or id(node) != lease.current_node_id:
        raise HTTPException(status_code=409, detail={"code": "position_changed"})
    geometry = getattr(state, "geometry", None)
    vision = getattr(state, "vision", None)
    binding = (
        vision.capture_binding_source(session_id, session)
        if vision is not None
        and vision.bound_session_id == session_id
        and not game.end_result
        and matching_hint_geometry(geometry, game.board_size)
        else None
    )
    return LiveHintPosition(
        session_id,
        session,
        game,
        node,
        game.board_size,
        {stone.coords for stone in game.stones},
        vision.expected_revision if binding is not None else None,
        binding,
        geometry,
    )


def begin_hint(request, user, lease: HintLease, source: tuple) -> HintIntent | None:
    state = request.app.state
    orchestrator = getattr(state, "physical_play", None)
    if orchestrator is None or not hint_transport_allowed(request):
        return None
    principal = hint_principal(request, user)
    registry = hint_registry(state)
    channel = (principal, lease.channel)
    intent = registry.begin(channel, lease.revision, source)
    if intent is not None:
        # The new request may reach us before the old request's dismiss. Fence
        # the old SHOW before using any await to resolve the new candidates.
        previous = registry.submitted_owner(channel)
        if previous is not None:
            orchestrator.revoke_ranked_hint(owner=previous)
    return intent


async def deliver_hint(request, intent, points, position_is_current, *, report=False) -> bool:
    if intent is None or not points:
        return False
    state = request.app.state
    orchestrator = getattr(state, "physical_play", None)
    if orchestrator is None:
        return False
    registry = hint_registry(state)

    def is_current():
        return (
            registry.current(intent) and hint_identity_is_current(request, intent.channel[0]) and position_is_current()
        )

    try:
        if not is_current():
            return False
        shown = await orchestrator.show_ranked_hint(
            points,
            owner=intent.owner,
            position_is_current=is_current,
            report=report,
            replace_owner=registry.prepare(intent),
        )
        return shown and is_current()
    except Exception:
        logger.exception("Failed to deliver physical hint")
        return False


async def release_hint(request, user, lease: HintLease) -> bool:
    if not hint_transport_allowed(request):
        return False
    state = request.app.state
    principal = hint_principal(request, user)
    owner = hint_registry(state).dismiss((principal, lease.channel), lease.revision)
    orchestrator = getattr(state, "physical_play", None)
    if orchestrator is None:
        return False
    try:
        return await orchestrator.dismiss_ranked_hint(owner=owner)
    except Exception:
        logger.exception("Failed to dismiss physical hint")
        return False
