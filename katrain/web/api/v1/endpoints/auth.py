from datetime import timedelta
import logging
from typing import Any, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from pydantic import BaseModel

from katrain.web.core.auth import verify_password, create_access_token, create_refresh_token
from katrain.web.core.box_sso import (
    BRIDGE_KEY_HEADER,
    COMPANION_BRIDGE_KEY_HEADER,
    GUEST_USERNAME,
    LOOPBACK_HOSTS,
    authorize_companion_bridge,
    is_guest_user,
    resolve_http_token,
    strict_box_sso_enabled,
)
from katrain.web.core.config import settings
from katrain.web.core import models_db
from katrain.web.models import User, UserInDB

logger = logging.getLogger("katrain_web")

router = APIRouter()

oauth2_scheme = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/auth/login")
# Optional variant (no auto 401) so we can fall back to the shared SSO cookie.
oauth2_scheme_optional = OAuth2PasswordBearer(tokenUrl=f"{settings.API_V1_STR}/auth/login", auto_error=False)

# Box-level SSO (see superpowers/tracks/box-sso-2026-07-13): the launcher (:8080)
# sets this 127.0.0.1-scoped cookie after a successful katrain login, so every app
# on the box shares one identity. The cookie is authoritative for ordinary user
# authentication.
SSO_COOKIE_NAME = "sb_token"
SSO_LOOPBACK_HOST = "127.0.0.1"


def _resolve_token(request: Request, header_token: Optional[str]) -> Optional[str]:
    """Select the credential allowed by the active server/strict-box mode."""
    return resolve_http_token(request, header_token)


def _issue_loopback_sso_cookie(request: Request, response: Response, access_token: str) -> None:
    """Persist a direct kiosk login only on the known loopback host.

    The explicit host gate preserves the Galaxy JSON-token flow and avoids
    emitting an invalid `Domain=127.0.0.1` cookie for other hosts.
    """
    if strict_box_sso_enabled() or request.url.hostname != SSO_LOOPBACK_HOST:
        return

    response.set_cookie(
        key=SSO_COOKIE_NAME,
        value=access_token,
        domain=SSO_LOOPBACK_HOST,
        path="/",
        httponly=True,
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


def _clear_loopback_sso_cookie(request: Request, response: Response) -> None:
    """Expire the shared SSO cookie only for a direct loopback logout."""
    if request.url.hostname != SSO_LOOPBACK_HOST:
        return

    response.delete_cookie(
        key=SSO_COOKIE_NAME,
        domain=SSO_LOOPBACK_HOST,
        path="/",
        httponly=True,
        samesite="lax",
    )


# Shadow user: placeholder hash that cannot pass verify_password (design 5.3)
SHADOW_USER_NO_LOCAL_AUTH = "SHADOW_USER_NO_LOCAL_AUTH"


class LoginRequest(BaseModel):
    username: str
    password: str


class Token(BaseModel):
    access_token: str
    token_type: str
    refresh_token: Optional[str] = None


class RefreshRequest(BaseModel):
    refresh_token: str


class BoxBootstrapRequest(BaseModel):
    username: Optional[str] = None
    public_username: Optional[str] = None
    generation: int
    remote_access_token: Optional[str] = None
    remote_refresh_token: Optional[str] = None
    operation_id: Optional[str] = None


class BoxClearRequest(BaseModel):
    generation: int
    operation_id: Optional[str] = None


class GuestBootstrapRequest(BaseModel):
    # Intentionally `Any`, not `int`: Pydantic v2 silently coerces a JSON `true`/
    # `false` to the plain int 1/0 for an `int`-typed field *before* any endpoint
    # code runs, which would make an `isinstance(..., bool)` guard dead code. By
    # keeping the raw value untouched here, `_validate_guest_bootstrap_generation`
    # can reject bool (and any other non-int) with a real 400, not a coerced pass-through.
    generation: Any
    operation_id: Optional[str] = None


async def get_user_from_token(token: str, repo: Any, box_sso: Any = None) -> User:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        username: str = payload.get("sub")
        if not isinstance(username, str) or _is_admin_username(username):
            raise credentials_exception
        # Only access tokens are Bearer credentials (2026-09-24). A refresh token lives 90 days and is for
        # /auth/refresh alone; before this check it also unlocked every endpoint, admin-only ones included.
        if payload.get("type") != "access":
            raise credentials_exception
        if strict_box_sso_enabled() and (box_sso is None or not box_sso.validates(payload.get("box_generation"))):
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    from katrain.web.core.db import run_sync_db

    user_dict = await run_sync_db(repo.get_user_by_username, username, target=repo)
    if user_dict is None:
        raise credentials_exception
    raw_tv = payload.get("tv", 0)
    user_tv = user_dict.get("token_version", 0)
    if type(raw_tv) is not int or raw_tv < 0 or type(user_tv) is not int or user_tv < 0 or raw_tv != user_tv:
        raise credentials_exception
    return User(**user_dict)


async def get_current_user(request: Request, token: Optional[str] = Depends(oauth2_scheme_optional)) -> User:
    resolved = _resolve_token(request, token)
    if not resolved:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return await get_user_from_token(
        resolved,
        request.app.state.user_repo,
        getattr(request.app.state, "box_sso", None),
    )


async def get_current_admin_user(request: Request, token: Optional[str] = Depends(oauth2_scheme_optional)) -> User:
    """Require an authenticated user with the is_admin flag. Shadow users never qualify."""
    # Preserve the public/server contract: admin endpoints require an explicit
    # Bearer token there. Strict Box mode has no browser Bearer path, so its
    # generation-bound Go cookie is the only permitted credential.
    resolved = _resolve_token(request, token) if strict_box_sso_enabled() else token
    if not resolved:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )
    current_user = await get_user_from_token(
        resolved,
        request.app.state.user_repo,
        getattr(request.app.state, "box_sso", None),
    )
    if not getattr(current_user, "is_admin", False):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin privileges required")
    return current_user


# Optional auth - returns None if not authenticated (header or shared SSO cookie).
async def get_current_user_optional(
    request: Request, token: Optional[str] = Depends(oauth2_scheme_optional)
) -> User | None:
    resolved = _resolve_token(request, token)
    if not resolved:
        return None
    try:
        return await get_user_from_token(
            resolved,
            request.app.state.user_repo,
            getattr(request.app.state, "box_sso", None),
        )
    except HTTPException:
        return None


async def require_writable_user(request: Request, token: Optional[str] = Depends(oauth2_scheme_optional)) -> User:
    """Like `get_current_user`, but 403s the reserved `guest` account.

    The central write-block for guest mode (R2-F1): every per-user HTTP route
    that persists data swaps its `Depends(get_current_user)` for this instead,
    so the guest can authenticate (read-only browsing) but can never create a
    row. See superpowers/tracks/box-sso-2026-07-13 guest-mode spec.
    """
    user = await get_current_user(request, token)
    if is_guest_user(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Guest is read-only")
    return user


def _is_admin_username(username: str) -> bool:
    """The admin identity namespace is never a public or box-local user."""
    return username.strip().lower().startswith("admin:")


def _get_or_create_shadow_user(repo: Any, username: str, public_username: Optional[str] = None) -> dict:
    """Get existing local user or create a shadow user for board-mode auth (design 5.3)."""
    if _is_admin_username(username):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Reserved username")
    user_dict = repo.get_user_by_username(username)
    if user_dict:
        return repo.set_public_username(user_dict["id"], public_username)
    return repo.create_user(
        username=username, hashed_password=SHADOW_USER_NO_LOCAL_AUTH, public_username=public_username
    )


def _validate_guest_bootstrap_generation(generation: Any) -> int:
    """Reject bool, any non-int, and non-positive values with a 400 (not 422).

    Scoped to /box-sso/guest-bootstrap only -- the pre-existing /box-sso/bootstrap
    endpoint has the same latent `int`-field coercion pattern but is out of scope
    for this fix.
    """
    if isinstance(generation, bool) or not isinstance(generation, int) or generation <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid generation")
    return generation


def _reject_reserved_username(username: str) -> None:
    """Public login/registration must not adopt guest or admin identities."""
    if (username or "").strip().lower() == GUEST_USERNAME or _is_admin_username(username):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Reserved username")


def _guest_row_has_data(repo: Any, user_id: int) -> bool:
    """True if the existing `guest` row is NOT pristine (R2-F7 / R3-F5 / R4-F6 / R5-F4).

    A closed, explicit contract over the real SQLAlchemy models: covers every
    user-FK table (owned rows), one attributable non-FK column (sync_queue,
    a String not a FK), and the named User profile fields compared to their
    real defaults -- NOT "any field diverging" (uuid/timestamps legitimately
    differ) and accepting both 0 (current models_db.User default) and 10000
    (legacy pre-billing-rework default) for credits.
    """
    session = repo.session_factory()
    try:
        user = session.query(models_db.User).filter(models_db.User.id == user_id).first()
        if user is None:
            return False
        if (
            user.rank != "20k"
            or user.net_wins != 0
            or user.elo_points != 0
            or user.credits not in (0, 10000)
            or user.is_admin is not False
            or user.avatar_url is not None
        ):
            return True

        owned_row_queries = [
            session.query(models_db.BaipuHistory).filter(models_db.BaipuHistory.user_id == user_id),
            session.query(models_db.UserGame).filter(models_db.UserGame.user_id == user_id),
            session.query(models_db.UserGameAnalysis)
            .join(models_db.UserGame, models_db.UserGameAnalysis.game_id == models_db.UserGame.id)
            .filter(models_db.UserGame.user_id == user_id),
            session.query(models_db.UserTsumegoProgress).filter(models_db.UserTsumegoProgress.user_id == user_id),
            session.query(models_db.UserTutorialProgress).filter(models_db.UserTutorialProgress.user_id == user_id),
            session.query(models_db.RatingHistory).filter(models_db.RatingHistory.user_id == user_id),
            session.query(models_db.Relationship).filter(models_db.Relationship.follower_id == user_id),
            session.query(models_db.Relationship).filter(models_db.Relationship.following_id == user_id),
            session.query(models_db.LiveCommentDB).filter(models_db.LiveCommentDB.user_id == user_id),
            session.query(models_db.ReportTask).filter(models_db.ReportTask.user_id == user_id),
            session.query(models_db.ReportTaskMove)
            .join(models_db.ReportTask, models_db.ReportTaskMove.task_id == models_db.ReportTask.id)
            .filter(models_db.ReportTask.user_id == user_id),
            session.query(models_db.PlatformGameDB).filter(models_db.PlatformGameDB.user_id == user_id),
            session.query(models_db.CreditTransaction).filter(models_db.CreditTransaction.user_id == user_id),
            # R4-F6: two distinct user FKs on RechargeOrder -- both must be checked.
            session.query(models_db.RechargeOrder).filter(models_db.RechargeOrder.user_id == user_id),
            session.query(models_db.RechargeOrder).filter(models_db.RechargeOrder.confirmed_by == user_id),
            session.query(models_db.RedeemCode).filter(models_db.RedeemCode.used_by == user_id),
            # R4-F6: SyncQueueEntry.user_id is a String(64), not an FK, but still
            # guest-attributable state -- must be checked too.
            session.query(models_db.SyncQueueEntry).filter(models_db.SyncQueueEntry.user_id == str(user_id)),
        ]
        return any(query.first() is not None for query in owned_row_queries)
    finally:
        session.close()


async def _activate_and_release_previous_user(request: Request, state: Any, generation: int, new_user_id: int) -> None:
    """Wraps `state.activate(...)`, releasing the PREVIOUS box user's platform
    connections if this bootstrap is handing the box to someone else.

    `state.activate` itself already tears down the previous generation's
    WebSockets when a generation is replaced WITHOUT a prior `box-sso/clear`
    (`BoxSSOState.activate`'s "Box generation replaced" branch) -- but until
    this function existed, that branch never released `_platform_user_ids`.
    The result: the next box user would hit `PlatformBusyError` (HTTP 409,
    "去设置里断开后再登录") for a platform connection they have NO way to
    reach, because `/status` correctly reports it as not theirs and the
    disconnect button only renders when it IS theirs -- a dead end until the
    service restarts. See `box_sso_clear`'s matching release, which only
    covers the "clear was called first" path.
    """
    prior_user_id = state.active_user_id
    await state.activate(generation, user_id=new_user_id)
    if prior_user_id is not None and prior_user_id != new_user_id:
        platform_manager = getattr(request.app.state, "platform_manager", None)
        if platform_manager is not None:
            await platform_manager.release_user(prior_user_id)


async def _require_bridge(request: Request, body, operation: str) -> tuple[Any, dict | None]:
    if not strict_box_sso_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    state = request.app.state.box_sso
    client_host = request.client.host if request.client else None
    if settings.KATRAIN_IDENTITY_GO_SOCKET:
        from katrain.web.core.identity_go_client import verify_go_operation, IdentityGoUnavailable

        payload = await request.json()
        if (
            client_host not in {"127.0.0.1", "::1"}
            or request.headers.get(BRIDGE_KEY_HEADER)
            or set(payload) != {"generation", "operation_id"}
            or type(payload.get("generation")) is not int
            or type(payload.get("operation_id")) is not str
        ):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
        try:
            approved = await verify_go_operation(
                settings.KATRAIN_IDENTITY_GO_SOCKET, body.operation_id, operation, body.generation
            )
        except IdentityGoUnavailable:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden") from None
        return state, approved
    if not state.authorize_bridge(client_host, request.headers.get(BRIDGE_KEY_HEADER)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    return state, None


def _reject_generation_regress(state, generation: int) -> None:
    """代号只许往前走 —— 而且要**在写任何状态之前**判。

    倒退或复用一个代号会让上一个人的 cookie 重新有效(`BoxSSOState.validates` 只认当前这一代),
    那个人就能读到现在这个人的成长数据。`activate` 自己也挡(那是最后一道),
    但它排在 `set_tokens` / `bind_user` 之后 —— 在那里抛就正好留下
    「云端 token 已经是新人的、代号还是旧人的」这个错配窗口。所以这里先判。
    """
    active = state.active_generation
    if active is not None and generation < active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="generation must not go backwards")


@router.post("/box-sso/bootstrap")
async def box_sso_bootstrap(request: Request, body: BoxBootstrapRequest) -> Any:
    state, approved = await _require_bridge(request, body, "bootstrap")
    if isinstance(body.generation, bool) or body.generation <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid generation")
    if approved is not None:
        body.username = approved["username"]
        body.public_username = approved.get("public_username")
    if (
        not body.username
        or not body.username.strip()
        or (approved is None and (not body.remote_access_token or not body.remote_refresh_token))
    ):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid bootstrap payload")
    _reject_generation_regress(state, body.generation)
    remote_client = getattr(request.app.state, "remote_client", None)
    if remote_client is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Board client unavailable")
    # A cloud account literally named "guest" must not collapse into the box's
    # reserved zero-persistence guest identity (see guest-mode spec CRO-1).
    _reject_reserved_username(body.username)
    if approved is None:
        remote_client.set_tokens(body.remote_access_token, body.remote_refresh_token)
    shadow_user = _get_or_create_shadow_user(request.app.state.user_repo, body.username, body.public_username)
    # Tie the cloud session to this local user so per-user queued work (rank events)
    # can tell whose session is currently up on a shared board.
    if approved is None:
        remote_client.bind_user(shadow_user["id"])
    else:
        remote_client.bind_identity(body.generation, user_id=shadow_user["id"])
    await _activate_and_release_previous_user(request, state, body.generation, shadow_user["id"])
    local_access = create_access_token(
        data={"sub": shadow_user["username"]},
        box_generation=body.generation,
        token_version=shadow_user.get("token_version", 0),
    )
    return {"access_token": local_access, "token_type": "bearer"}


@router.post("/box-sso/clear")
async def box_sso_clear(request: Request, body: BoxClearRequest) -> Any:
    state, _approved = await _require_bridge(request, body, "clear")
    # Capture BEFORE clear() wipes it -- clear() resets active_user_id to None
    # as part of tearing the generation down.
    released_user_id = state.active_user_id
    if not await state.clear(body.generation):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Stale generation")
    remote_client = getattr(request.app.state, "remote_client", None)
    if remote_client is not None:
        remote_client.clear_tokens()
    # Release this user's platform connections (see auth/logout's non-strict
    # counterpart) so the next box user doesn't hit a 409 trying to log into
    # a platform the PREVIOUS box user was using.
    platform_manager = getattr(request.app.state, "platform_manager", None)
    if platform_manager is not None and released_user_id is not None:
        await platform_manager.release_user(released_user_id)
    return {"ok": True}


@router.post("/box-sso/guest-bootstrap")
async def box_sso_guest_bootstrap(request: Request, body: GuestBootstrapRequest) -> Any:
    """Mint a LOCAL katrain JWT for the reserved `guest` account (no remote/cloud
    tokens). Guarded by a pristine-row check so a legacy real `guest` shadow row
    with accumulated data is never adopted (409). See guest-mode spec R1-F6/R2-F7.
    """
    state, approved = await _require_bridge(request, body, "guest-bootstrap")
    if approved is not None and approved.get("username") != GUEST_USERNAME:
        raise HTTPException(status_code=403, detail="Forbidden")
    generation = _validate_guest_bootstrap_generation(body.generation)
    _reject_generation_regress(state, generation)
    repo = request.app.state.user_repo
    existing = repo.get_user_by_username(GUEST_USERNAME)
    if existing is not None:
        # R2-F7: a legacy real "guest" (board-mode shadow) also has the sentinel hash;
        # only adopt a PRISTINE row. Any accumulated personalization -> fail closed.
        if existing.get("hashed_password") != SHADOW_USER_NO_LOCAL_AUTH or _guest_row_has_data(repo, existing["id"]):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="guest identity conflict")
    shadow_user = _get_or_create_shadow_user(repo, GUEST_USERNAME)
    # Defensive: guest must never carry a prior real session's cloud credentials.
    remote_client = getattr(request.app.state, "remote_client", None)
    if remote_client is not None and hasattr(remote_client, "clear_tokens"):
        remote_client.clear_tokens()
    await _activate_and_release_previous_user(request, state, generation, shadow_user["id"])
    return {
        "access_token": create_access_token(
            data={"sub": shadow_user["username"]},
            box_generation=generation,
            token_version=shadow_user.get("token_version", 0),
        ),
        "token_type": "bearer",
    }


@router.post("/box-sso/companion-session")
async def box_sso_companion_session(request: Request) -> Any:
    """Derive a short-lived sb_go_token bound to the active box generation for companion-gateway.

    Loopback-only and bridge-key authenticated; never advances generation or touches cloud tokens.
    """
    if not strict_box_sso_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")
    client_host = request.client.host if request.client else None
    if client_host not in LOOPBACK_HOSTS:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")
    if settings.KATRAIN_IDENTITY_GO_SOCKET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Identity Go socket companion-session unsupported",
        )
    state = getattr(request.app.state, "box_sso", None)
    if state is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Box SSO unavailable")

    companion_ok = authorize_companion_bridge(client_host, request.headers.get(COMPANION_BRIDGE_KEY_HEADER))
    smartbox_ok = state.authorize_bridge(client_host, request.headers.get(BRIDGE_KEY_HEADER))
    if not (companion_ok or smartbox_ok):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    generation = state.active_generation
    user_id = state.active_user_id
    if generation is None or user_id is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No active box SSO session")

    user_dict = request.app.state.user_repo.get_user_by_id(user_id)
    if user_dict is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Active box user not found")

    is_guest = user_dict.get("username") == GUEST_USERNAME
    ttl_seconds = 600
    token = create_access_token(
        data={
            "sub": user_dict["username"],
            "companion": True,
            "user_id": user_id,
            "is_guest": is_guest,
        },
        expires_delta=timedelta(seconds=ttl_seconds),
        box_generation=generation,
        token_version=user_dict.get("token_version", 0),
    )
    return {
        "sb_go_token": token,
        "access_token": token,
        "token_type": "bearer",
        "expires_in": ttl_seconds,
        "generation": generation,
        "user_id": user_id,
        "is_guest": is_guest,
    }


@router.post("/login", response_model=Token)
async def login(request: Request, login_data: LoginRequest, response: Response) -> Any:
    if strict_box_sso_enabled():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Direct login disabled")
    _reject_reserved_username(login_data.username)
    remote_client = getattr(request.app.state, "remote_client", None)

    if remote_client is not None:
        # Board mode: forward to remote server (design 5.1)
        try:
            candidate = await remote_client.login(login_data.username, login_data.password)
        except httpx.HTTPStatusError as e:
            from katrain.web.core.remote_client import CloudIdentityChangedError

            if isinstance(e, CloudIdentityChangedError):
                raise HTTPException(status_code=409, detail={"code": "identity_changed"}) from None
            if e.response.status_code == 401:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Incorrect username or password",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            raise HTTPException(status_code=e.response.status_code, detail="Remote authentication failed") from None
        except (httpx.RequestError, ValueError):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Cannot connect to remote server",
            )

        return _install_board_login(request, response, candidate)

    # Server mode: local authentication
    repo = request.app.state.user_repo
    user_dict = repo.get_user_by_login_name(login_data.username)
    if user_dict:
        _reject_reserved_username(user_dict["username"])
    if not user_dict or not verify_password(login_data.password, user_dict["hashed_password"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user_tv = user_dict.get("token_version", 0)
    access_token = create_access_token(data={"sub": user_dict["username"]}, token_version=user_tv)
    refresh_token = create_refresh_token(data={"sub": user_dict["username"]}, token_version=user_tv)
    _issue_loopback_sso_cookie(request, response, access_token)
    return {"access_token": access_token, "token_type": "bearer", "refresh_token": refresh_token}


@router.post("/refresh", response_model=Token)
async def refresh(request: Request, body: RefreshRequest) -> Any:
    """Exchange a valid refresh token for a new access token."""
    if strict_box_sso_enabled():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Direct refresh disabled")
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired refresh token",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(body.refresh_token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        token_type: str = payload.get("type")
        username: str = payload.get("sub")
        if token_type != "refresh" or not isinstance(username, str) or _is_admin_username(username):
            raise credentials_exception
    except JWTError:
        raise credentials_exception

    repo = request.app.state.user_repo
    user_dict = repo.get_user_by_username(username)
    if user_dict is None:
        raise credentials_exception
    raw_tv = payload.get("tv", 0)
    user_tv = user_dict.get("token_version", 0)
    if type(raw_tv) is not int or raw_tv < 0 or type(user_tv) is not int or user_tv < 0 or raw_tv != user_tv:
        raise credentials_exception

    # Board mode: also refresh remote tokens (best-effort, design 5.1)
    remote_client = getattr(request.app.state, "remote_client", None)
    if remote_client is not None:
        try:
            await remote_client._refresh_access_token()
        except Exception:
            logger.debug("Remote token refresh failed (best-effort), local refresh continues")

    new_access_token = create_access_token(data={"sub": username}, token_version=user_tv)
    return {"access_token": new_access_token, "token_type": "bearer"}


def _install_board_login(request: Request, response: Response, candidate) -> dict:
    """No await between the generation check and installing a verified candidate.

    Password input or a submitted phone is never used as the local account name.
    Existing shadows retain their existing local UUID and personalization.
    """
    from katrain.web.core.credentials import save_refresh_token
    from katrain.web.core.remote_client import CloudIdentityChangedError

    remote = request.app.state.remote_client
    try:
        remote.assert_login_candidate(candidate)
        username = candidate.user["username"]
        _reject_reserved_username(username)
        shadow_user = _get_or_create_shadow_user(
            request.app.state.user_repo, username, candidate.user.get("public_username")
        )
        if candidate.tokens.get("refresh_token"):
            save_refresh_token(settings.DEVICE_ID, candidate.tokens["refresh_token"])
        remote.install_login_candidate(candidate, user_id=shadow_user["id"])
    except CloudIdentityChangedError:
        raise HTTPException(status_code=409, detail={"code": "identity_changed"}) from None
    shadow_tv = shadow_user.get("token_version", 0)
    access_token = create_access_token(data={"sub": shadow_user["username"]}, token_version=shadow_tv)
    refresh_token = create_refresh_token(data={"sub": shadow_user["username"]}, token_version=shadow_tv)
    _issue_loopback_sso_cookie(request, response, access_token)
    return {"access_token": access_token, "token_type": "bearer", "refresh_token": refresh_token}


@router.post("/register", response_model=User)
async def register(request: Request) -> Any:
    if strict_box_sso_enabled():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Direct registration disabled")
    raise HTTPException(status_code=400, detail={"code": "phone_verification_required"})


@router.get("/me", response_model=User)
async def read_users_me(current_user: User = Depends(get_current_user)) -> Any:
    return current_user


@router.post("/logout")
async def logout(request: Request, response: Response, current_user: User = Depends(get_current_user)) -> Any:
    """Logout and cleanup user's active sessions"""
    if strict_box_sso_enabled():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Use Box SSO bridge clear")
    from katrain.web.session import SessionManager, LobbyManager

    _clear_loopback_sso_cookie(request, response)

    # Invalidate a pending candidate before the first external await. A platform
    # teardown can be slow, and must never allow an older login to install itself
    # while this logout is already in progress.
    remote_client = getattr(request.app.state, "remote_client", None)
    if remote_client is not None:
        remote_client.clear_tokens()
        from katrain.web.core.credentials import delete_credentials

        delete_credentials(settings.DEVICE_ID)

    # Release any platform (星阵/OGS/...) connections this user holds on the
    # shared box's ONE global adapter-per-platform, without deleting their
    # saved credentials -- see PlatformManager.release_user. Otherwise the
    # next person to log into this box hits a 409 "someone else is connected"
    # trying to log into a platform THIS user was using, with nothing on
    # screen explaining why.
    platform_manager = getattr(request.app.state, "platform_manager", None)
    if platform_manager is not None:
        await platform_manager.release_user(current_user.id)

    # Clean up from lobby if present
    lobby_manager: LobbyManager = request.app.state.lobby_manager
    with lobby_manager._lock:
        if current_user.id in lobby_manager._online_users:
            # Close all lobby websockets for this user
            sockets = list(lobby_manager._online_users.pop(current_user.id, []))
            for ws in sockets:
                try:
                    # Send a logout notification before closing
                    import asyncio

                    asyncio.create_task(ws.close(code=1000, reason="User logged out"))
                except:
                    pass

    # Clean up from matchmaker queue if present
    matchmaker = request.app.state.matchmaker
    matchmaker.remove_from_queue(current_user.id)

    # Find and cleanup any multiplayer sessions where user is a player
    session_manager: SessionManager = request.app.state.session_manager
    sessions_to_cleanup = []
    with session_manager._lock:
        for session_id, session in session_manager._sessions.items():
            if session.player_b_id == current_user.id or session.player_w_id == current_user.id:
                sessions_to_cleanup.append(session_id)

    # Handle forfeit for each active game
    for session_id in sessions_to_cleanup:
        try:
            session = session_manager.get_session(session_id)
            # Determine winner (the other player)
            winner_id = session.player_w_id if session.player_b_id == current_user.id else session.player_b_id

            # Broadcast game end
            session_manager.broadcast_to_session(
                session_id,
                {
                    "type": "game_end",
                    "data": {
                        "reason": "forfeit",
                        "winner_id": winner_id,
                        "leaver_id": current_user.id,
                        "result": f"{'W' if session.player_b_id == current_user.id else 'B'}+Forfeit",
                    },
                },
            )

            # Record game result (best-effort — must not block session cleanup).
            # Route through record_multiplayer_game (the single guarded recording
            # path); it skips synthetic opponent ids (<=0), so engine games record
            # only the human. NOTE: GameRepository has no `record_game` method --
            # the previous call here always raised AttributeError and recorded nothing.
            # Guest never persists a result (belt-and-suspenders: the guest cannot
            # actually reach here since it can't enter the lobby / become a
            # multiplayer participant, but guard the write anyway).
            game_repo = request.app.state.game_repo
            if game_repo and not is_guest_user(current_user):
                try:
                    game_repo.record_multiplayer_game(
                        sgf_content=session.katrain.get_sgf(),
                        result=f"{'W' if session.player_b_id == current_user.id else 'B'}+Forfeit",
                        game_type=getattr(session, "game_type", "free"),
                        black_id=session.player_b_id,
                        white_id=session.player_w_id,
                    )
                except Exception as rec_err:
                    import logging

                    logging.getLogger("katrain_web").error(f"Failed to record forfeit on logout: {rec_err}")

            # Remove session
            session_manager.remove_session(session_id)
        except Exception as e:
            import logging

            logging.getLogger("katrain_web").error(f"Error cleaning up session {session_id}: {e}")

    return {"status": "ok", "message": "Logged out successfully"}
