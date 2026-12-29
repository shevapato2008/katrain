"""Private mainland-phone authentication, using the cloud as sole account authority."""

from typing import Annotated, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from katrain.web.api.v1.endpoints.auth import (
    Token,
    _install_board_login,
    _is_admin_username,
    _issue_loopback_sso_cookie,
    get_current_user,
    oauth2_scheme_optional,
)
from katrain.web.core.auth import create_access_token, create_refresh_token
from katrain.web.core.box_sso import is_guest_user, strict_box_sso_enabled
from katrain.web.core.config import settings
from katrain.web.core.phone import normalize_phone
from katrain.web.core.remote_client import CloudIdentityChangedError
from katrain.web.models import User


class PrivatePhoneRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private_handler(request):
            try:
                response = await handler(request)
            except RequestValidationError as error:
                # Pydantic's default errors include the submitted password/code/
                # phone as `input`. Return only our small public error vocabulary.
                fields = {item["loc"][-1] for item in error.errors()}
                if "phone" in fields:
                    code = "invalid_phone"
                elif "code" in fields:
                    code = "invalid_code"
                elif "public_username" in fields:
                    code = "invalid_public_username"
                elif fields & {"password", "new_password"} or (
                    "current_password" in fields and request.url.path.endswith("/continue")
                ):
                    code = "invalid_password"
                else:
                    code = "challenge_invalid"
                return JSONResponse(
                    status_code=400, content={"detail": {"code": code}}, headers={"Cache-Control": "no-store"}
                )
            except (ResponseValidationError, SQLAlchemyError):
                # The service transaction has already rolled back. Database
                # errors carry bound phone/code parameters even with echo=False;
                # contain them here without logging or chaining the exception.
                return JSONResponse(
                    status_code=503,
                    content={"detail": {"code": "sms_unavailable"}},
                    headers={"Cache-Control": "no-store"},
                )
            except HTTPException as error:
                error.headers = {**(error.headers or {}), "Cache-Control": "no-store"}
                raise
            response.headers["Cache-Control"] = "no-store"
            return response

        return private_handler


router = APIRouter(route_class=PrivatePhoneRoute)


class PhoneChallengeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    phone: str = Field(strict=True, min_length=1, max_length=32)
    purpose: Literal["login", "bind", "reset"]
    flow_id: str = Field(strict=True, min_length=22, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class PhoneLoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    challenge_id: str = Field(strict=True, min_length=16, max_length=128)
    code: str = Field(strict=True, min_length=6, max_length=6, pattern=r"^[0-9]{6}$")
    flow_id: str = Field(strict=True, min_length=22, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class PhoneRegisterRequest(PhoneLoginRequest):
    public_username: str = Field(strict=True, max_length=128)
    password: str = Field(strict=True, max_length=1024)


def _require_integer_grant(value):
    if type(value) is not int:
        raise ValueError("Phone signup grant must be an integer")
    return value


# Accept historical 5000-credit responses during rolling upgrades.
SignupGrantCredits = Annotated[Literal[0, 2000, 5000], BeforeValidator(_require_integer_grant)]


class PhoneRegisterResponse(Token):
    signup_grant_credits: SignupGrantCredits


class PhoneContinueRequest(PhoneLoginRequest):
    public_username: str = Field(strict=True, max_length=128)
    current_password: str | None = Field(default=None, strict=True, max_length=1024)


class PhonePasswordRequest(PhoneLoginRequest):
    new_password: str = Field(strict=True, max_length=1024)


class PhoneResetPasswordRequest(PhoneLoginRequest):
    new_password: str = Field(strict=True, min_length=1, max_length=1024)


class PhoneBindRequest(PhoneLoginRequest):
    # Missing/empty passwords must reach the service's independently committed
    # reauthentication counter instead of bypassing it in request validation.
    current_password: str | None = Field(default=None, strict=True, max_length=1024)


class PhoneChallengeResponse(BaseModel):
    challenge_id: str
    retry_after: int
    expires_in: int
    delivery: Literal["sent", "unknown"]


class PhoneStatusResponse(BaseModel):
    bound: bool
    masked_phone: str | None = None


class PhoneBindResponse(PhoneStatusResponse):
    # Older cloud versions do not report this additive outcome.
    signup_grant_credits: SignupGrantCredits = 0


def get_phone_otp_service(request: Request):
    from katrain.web.core.phone_otp import PhoneOtpService

    return PhoneOtpService(request.app.state.user_repo.session_factory, settings)


def _raise_service_error(error):
    detail = {"code": error.code}
    if error.retry_after is not None:
        detail["retry_after"] = error.retry_after
    if error.mode in {"register", "complete"}:
        detail["mode"] = error.mode
    raise HTTPException(status_code=error.status_code, detail=detail) from None


def _raise_remote_error(error):
    if isinstance(error, CloudIdentityChangedError):
        raise HTTPException(status_code=409, detail={"code": "identity_changed"}) from None
    if isinstance(error, httpx.HTTPStatusError):
        allowed = {
            "profile_required",
            "profile_already_complete",
            "invalid_public_username",
            "reserved_public_username",
            "public_username_taken",
            "account_password_required",
            "invalid_password",
            "invalid_phone",
            "invalid_code",
            "challenge_invalid",
            "challenge_expired",
            "challenge_used",
            "authentication_required",
            "bind_reauth_failed",
            "bind_not_allowed",
            "phone_in_use",
            "identity_changed",
            "sms_limited",
            "otp_locked",
            "bind_reauth_locked",
            "sms_unavailable",
            "sms_rejected",
        }
        try:
            detail = error.response.json().get("detail")
            if isinstance(detail, dict) and detail.get("code") in allowed:
                safe_detail = {"code": detail["code"]}
                if detail.get("code") == "profile_required" and detail.get("mode") in {"register", "complete"}:
                    safe_detail["mode"] = detail["mode"]
                retry_after = detail.get("retry_after")
                if type(retry_after) is int and 0 <= retry_after <= 86400:
                    safe_detail["retry_after"] = retry_after
                raise HTTPException(status_code=error.response.status_code, detail=safe_detail) from None
        except (ValueError, AttributeError):
            pass
    raise HTTPException(status_code=503, detail={"code": "sms_unavailable"}) from None


async def _phone_user(request: Request, token: str | None = Depends(oauth2_scheme_optional)) -> User:
    try:
        return await get_current_user(request, token)
    except HTTPException:
        raise HTTPException(status_code=401, detail={"code": "authentication_required"}) from None


def _require_bind_actor(user: User) -> None:
    if (
        is_guest_user(user)
        or user.is_admin
        or user.username.strip().lower() == "admin"
        or _is_admin_username(user.username)
    ):
        raise HTTPException(status_code=403, detail={"code": "bind_not_allowed"})


@router.post("/challenges", response_model=PhoneChallengeResponse)
async def phone_challenge(
    request: Request, body: PhoneChallengeRequest, token: str | None = Depends(oauth2_scheme_optional)
):
    from katrain.web.core.phone_otp import PhoneOtpError

    actor = None
    try:
        normalize_phone(body.phone)
    except ValueError:
        raise HTTPException(status_code=400, detail={"code": "invalid_phone"}) from None
    if body.purpose == "bind":
        actor = await _phone_user(request, token)
        _require_bind_actor(actor)
    elif strict_box_sso_enabled():
        raise HTTPException(status_code=403, detail={"code": "bind_not_allowed"})
    remote = getattr(request.app.state, "remote_client", None)
    if remote is not None:
        try:
            return await remote.phone_challenge(body.model_dump(), expected_user_id=actor.id if actor else None)
        except (httpx.HTTPError, ValueError) as error:
            _raise_remote_error(error)
    try:
        # Both deployed sites currently have an empty proxy trust list. Do not
        # consume attacker-controlled forwarded headers, even their first value.
        return await get_phone_otp_service(request).request_challenge(
            phone=body.phone,
            purpose=body.purpose,
            flow_id=body.flow_id,
            client_ip=request.client.host if request.client else "unknown",
            actor_id=actor.id if actor else None,
        )
    except PhoneOtpError as error:
        _raise_service_error(error)


@router.post("/login", response_model=Token)
async def phone_login(request: Request, response: Response, body: PhoneLoginRequest):
    from katrain.web.core.phone_otp import PhoneOtpError

    if strict_box_sso_enabled():
        raise HTTPException(status_code=403, detail={"code": "bind_not_allowed"})
    remote = getattr(request.app.state, "remote_client", None)
    if remote is not None:
        try:
            candidate = await remote.phone_login(body.model_dump())
        except (httpx.HTTPError, ValueError) as error:
            _raise_remote_error(error)
        return _install_board_login(request, response, candidate)
    try:
        user = get_phone_otp_service(request).login(**body.model_dump())
    except PhoneOtpError as error:
        _raise_service_error(error)
    tv = user.get("token_version", 0)
    access = create_access_token(data={"sub": user["username"]}, token_version=tv)
    refresh = create_refresh_token(data={"sub": user["username"]}, token_version=tv)
    _issue_loopback_sso_cookie(request, response, access)
    return {"access_token": access, "refresh_token": refresh, "token_type": "bearer"}


@router.post("/register", response_model=PhoneRegisterResponse)
async def phone_register(request: Request, response: Response, body: PhoneRegisterRequest):
    from katrain.web.core.phone_otp import PhoneOtpError

    if strict_box_sso_enabled():
        raise HTTPException(status_code=403, detail={"code": "bind_not_allowed"})
    remote = getattr(request.app.state, "remote_client", None)
    if remote is not None:
        try:
            candidate = await remote.phone_register(body.model_dump())
        except (httpx.HTTPError, ValueError) as error:
            _raise_remote_error(error)
        grant = candidate.tokens.get("signup_grant_credits")
        # Validate the authoritative outcome before changing local identity.
        if type(grant) is not int or grant not in {0, 2000, 5000}:
            raise HTTPException(status_code=503, detail={"code": "sms_unavailable"})
        return {**_install_board_login(request, response, candidate), "signup_grant_credits": grant}
    try:
        user = get_phone_otp_service(request).register(**body.model_dump())
    except PhoneOtpError as error:
        _raise_service_error(error)
    tv = user.get("token_version", 0)
    access = create_access_token(data={"sub": user["username"]}, token_version=tv)
    refresh = create_refresh_token(data={"sub": user["username"]}, token_version=tv)
    _issue_loopback_sso_cookie(request, response, access)
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "bearer",
        "signup_grant_credits": user["signup_grant_credits"],
    }


@router.get("/status", response_model=PhoneStatusResponse, response_model_exclude_none=True)
async def phone_status(request: Request, user: User = Depends(_phone_user)):
    from katrain.web.core.phone_otp import PhoneOtpError

    remote = getattr(request.app.state, "remote_client", None)
    if remote is not None:
        try:
            return await remote.phone_status(expected_user_id=user.id)
        except (httpx.HTTPError, ValueError) as error:
            _raise_remote_error(error)
    try:
        return get_phone_otp_service(request).status(user_id=user.id)
    except PhoneOtpError as error:
        _raise_service_error(error)


@router.post("/continue", response_model=PhoneRegisterResponse)
async def phone_continue(request: Request, response: Response, body: PhoneContinueRequest):
    from katrain.web.core.phone_otp import PhoneOtpError

    if strict_box_sso_enabled():
        raise HTTPException(status_code=403, detail={"code": "bind_not_allowed"})
    remote = getattr(request.app.state, "remote_client", None)
    if remote is not None:
        try:
            candidate = await remote.phone_continue(body.model_dump())
        except (httpx.HTTPError, ValueError) as error:
            _raise_remote_error(error)
        grant = candidate.tokens.get("signup_grant_credits")
        if type(grant) is not int or grant not in {0, 2000, 5000}:
            raise HTTPException(status_code=503, detail={"code": "sms_unavailable"})
        return {**_install_board_login(request, response, candidate), "signup_grant_credits": grant}
    try:
        user = get_phone_otp_service(request).continue_login(**body.model_dump())
    except PhoneOtpError as error:
        _raise_service_error(error)
    tv = user.get("token_version", 0)
    access = create_access_token(data={"sub": user["username"]}, token_version=tv)
    refresh = create_refresh_token(data={"sub": user["username"]}, token_version=tv)
    _issue_loopback_sso_cookie(request, response, access)
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "bearer",
        "signup_grant_credits": user["signup_grant_credits"],
    }


@router.post("/reset-password", response_model=Token)
async def phone_reset_password(request: Request, response: Response, body: PhoneResetPasswordRequest):
    from katrain.web.core.phone_otp import PhoneOtpError

    if strict_box_sso_enabled():
        raise HTTPException(status_code=403, detail={"code": "bind_not_allowed"})
    remote = getattr(request.app.state, "remote_client", None)
    if remote is not None:
        try:
            candidate = await remote.phone_reset_password(body.model_dump())
        except (httpx.HTTPError, ValueError) as error:
            _raise_remote_error(error)
        return _install_board_login(request, response, candidate)
    try:
        user = get_phone_otp_service(request).reset_password(**body.model_dump())
    except PhoneOtpError as error:
        _raise_service_error(error)
    tv = user.get("token_version", 0)
    access = create_access_token(data={"sub": user["username"]}, token_version=tv)
    refresh = create_refresh_token(data={"sub": user["username"]}, token_version=tv)
    _issue_loopback_sso_cookie(request, response, access)
    return {"access_token": access, "refresh_token": refresh, "token_type": "bearer"}


@router.post("/password", status_code=204)
async def phone_password(request: Request, body: PhonePasswordRequest, user: User = Depends(_phone_user)):
    from katrain.web.core.phone_otp import PhoneOtpError

    _require_bind_actor(user)
    remote = getattr(request.app.state, "remote_client", None)
    if remote is not None:
        try:
            await remote.phone_password(body.model_dump(), expected_user_id=user.id)
        except (httpx.HTTPError, ValueError) as error:
            _raise_remote_error(error)
    else:
        try:
            get_phone_otp_service(request).set_password(user_id=user.id, **body.model_dump())
        except PhoneOtpError as error:
            _raise_service_error(error)
    return Response(status_code=204)


@router.post("/bind", response_model=PhoneBindResponse, response_model_exclude_none=True)
async def phone_bind(request: Request, body: PhoneBindRequest, user: User = Depends(_phone_user)):
    from katrain.web.core.phone_otp import PhoneOtpError

    _require_bind_actor(user)
    remote = getattr(request.app.state, "remote_client", None)
    if remote is not None:
        try:
            return await remote.phone_bind(body.model_dump(), expected_user_id=user.id)
        except (httpx.HTTPError, ValueError) as error:
            _raise_remote_error(error)
    try:
        return get_phone_otp_service(request).bind(user_id=user.id, **body.model_dump())
    except PhoneOtpError as error:
        _raise_service_error(error)
