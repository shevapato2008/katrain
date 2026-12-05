"""Strict SmartBox bridge state and browser credential selection."""

from __future__ import annotations

import asyncio
import hmac
import inspect
import logging
import os
from pathlib import Path
from typing import Any

import httpx

from katrain.web.core.config import settings

BRIDGE_KEY_HEADER = "x-smartbox-bridge-key"
COMPANION_BRIDGE_KEY_HEADER = "x-companion-bridge-key"
DEFAULT_COMPANION_BRIDGE_KEY_PATH = "/etc/smartbox/companion-bridge.key"
DEFAULT_COMPANION_INTERNAL_URL = "http://127.0.0.1:8095"
GO_COOKIE_NAME = "sb_go_token"
LOOPBACK_HOSTS = {"127.0.0.1", "::1"}

_logger = logging.getLogger("katrain_web")
_background_companion_tasks: set[asyncio.Task[Any]] = set()

# Reserved local account for guest mode (see superpowers/tracks/box-sso-2026-07-13
# guest-mode spec). Nobody may register or log in as this username directly --
# only the guest-bootstrap bridge endpoint may mint tokens for it.
GUEST_USERNAME = "guest"


def is_guest_user(user: Any) -> bool:
    return user is not None and getattr(user, "username", None) == GUEST_USERNAME


def strict_box_sso_enabled() -> bool:
    return settings.KATRAIN_MODE == "board" and settings.KATRAIN_BOX_SSO


def read_companion_bridge_key() -> str | None:
    key_path = os.getenv("SMARTBOX_COMPANION_BRIDGE_KEY_PATH", DEFAULT_COMPANION_BRIDGE_KEY_PATH)
    try:
        key = Path(key_path).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return key or None


def authorize_companion_bridge(client_host: str | None, presented_key: str | None) -> bool:
    if settings.KATRAIN_IDENTITY_GO_SOCKET:
        return False
    if client_host not in LOOPBACK_HOSTS or not presented_key:
        return False
    expected = read_companion_bridge_key()
    return bool(expected) and hmac.compare_digest(expected, presented_key)


async def post_companion_internal(path: str, payload: dict[str, Any], *, timeout: float = 1.0) -> bool:
    base_url = os.getenv("SMARTBOX_COMPANION_INTERNAL_URL", DEFAULT_COMPANION_INTERNAL_URL).rstrip("/")
    headers: dict[str, str] = {}
    bridge_key = read_companion_bridge_key()
    if bridge_key:
        headers["X-Companion-Bridge-Key"] = bridge_key
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            resp = await client.post(f"{base_url}{path}", json=payload, headers=headers)
            return 200 <= resp.status_code < 300
    except Exception as exc:
        _logger.debug("Companion internal POST %s failed (best-effort): %s", path, exc)
        return False


async def emit_companion_internal_event(
    app: Any, path: str, payload: dict[str, Any], *, wait: bool = False
) -> None:
    dispatcher = getattr(getattr(app, "state", None), "companion_event_dispatcher", None)
    if callable(dispatcher):
        res = dispatcher(path, payload)
        if inspect.isawaitable(res):
            await res
        return
    if wait:
        await post_companion_internal(path, payload)
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(post_companion_internal(path, payload))
    _background_companion_tasks.add(task)
    task.add_done_callback(_background_companion_tasks.discard)


class BoxSSOState:
    def __init__(self, bridge_key_path: str):
        self.bridge_key_path = Path(bridge_key_path)
        self.active_generation: int | None = None
        # Which local user_id this box generation was activated for -- set by
        # bootstrap/guest-bootstrap, read (and cleared) by the endpoint layer
        # on box_sso_clear so it can release that user's platform connections
        # (see PlatformManager.release_user). None if never set (e.g. a box
        # running an older client, or a generation activated before this was
        # added) -- the caller must treat that as "nothing to release", not
        # guess a user.
        self.active_user_id: int | None = None
        self._sockets: set[Any] = set()
        self.on_revoke_generation = None
        self._revoke_listeners: list[Any] = []

    def add_revoke_listener(self, callback: Any) -> None:
        if callback is not None and callback not in self._revoke_listeners:
            self._revoke_listeners.append(callback)

    async def _notify_revoke(self, generation: int) -> None:
        if self.on_revoke_generation is not None:
            result = self.on_revoke_generation(generation)
            if inspect.isawaitable(result):
                await result
        for listener in list(self._revoke_listeners):
            if listener is self.on_revoke_generation:
                continue
            try:
                result = listener(generation)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                _logger.warning("box_sso revoke listener failed for generation %s", generation, exc_info=True)

    def authorize_bridge(self, client_host: str | None, presented_key: str | None) -> bool:
        if settings.KATRAIN_IDENTITY_GO_SOCKET:
            return False  # S4 never reads or accepts the shared static key.
        if client_host not in LOOPBACK_HOSTS or not presented_key:
            return False
        try:
            expected = self.bridge_key_path.read_text(encoding="utf-8").strip()
        except OSError:
            return False
        return bool(expected) and hmac.compare_digest(expected, presented_key)

    async def activate(self, generation: int, user_id: int | None = None) -> None:
        """换一代 = 换一个人。**代号只许往前走。**

        代号是上一个人的凭据失效的唯一依据(`validates` 只认当前这一代)。倒退或复用一个代号,
        等于把上一个人的 cookie 重新变成有效的 —— 那个人还能读到现在这个人的成长数据。

        今天 launcher 发的代号是 `max(持久高水位, 上一代) + 1`(smartbox-software
        `setup-wizard/app/services/box_identity.py`),严格递增。但那是**另一个仓**的行为:
        这里不该把自己的安全性建在它身上,闸要建在操作数所在的这一侧。

        ⚠️ `active_generation` 只在内存里:服务一重启它就是 None,此时任何正整数都接受
        (重启已经让所有旧 cookie 失效了,没有可被复活的东西)。
        """
        if isinstance(generation, bool) or generation <= 0:
            raise ValueError("generation must be a positive integer")
        if self.active_generation is not None and generation < self.active_generation:
            raise ValueError("generation must not go backwards")
        if self.active_generation is not None and generation != self.active_generation:
            old_generation = self.active_generation
            await self._close_sockets("Box generation replaced")
            await self._notify_revoke(old_generation)
        self.active_generation = generation
        self.active_user_id = user_id

    def validates(self, generation: Any) -> bool:
        return (
            isinstance(generation, int)
            and not isinstance(generation, bool)
            and generation == self.active_generation
        )

    def register_socket(self, websocket: Any) -> None:
        self._sockets.add(websocket)

    def discard_socket(self, websocket: Any) -> None:
        self._sockets.discard(websocket)

    async def clear(self, generation: int) -> bool:
        if not self.validates(generation):
            return False
        self.active_generation = None
        self.active_user_id = None
        await self._close_sockets("Box session revoked")
        await self._notify_revoke(generation)
        return True

    async def _close_sockets(self, reason: str) -> None:
        sockets = tuple(self._sockets)
        self._sockets.clear()
        for websocket in sockets:
            try:
                await websocket.close(code=1008, reason=reason)
            except Exception:
                pass


def resolve_http_token(request: Any, header_token: str | None) -> str | None:
    if strict_box_sso_enabled():
        return request.cookies.get(GO_COOKIE_NAME)
    return request.cookies.get("sb_token") or header_token


def resolve_websocket_token(websocket: Any) -> str | None:
    expected_origin = f"{'https' if websocket.url.scheme == 'wss' else 'http'}://{websocket.url.netloc}"
    if strict_box_sso_enabled():
        if websocket.headers.get("origin") != expected_origin:
            return None
        return websocket.cookies.get(GO_COOKIE_NAME)
    if "token" in websocket.query_params:
        return websocket.query_params.get("token")
    # Server-to-server clients can send credentials explicitly. Browser cookie
    # sockets still require the same origin; strict box browsers only use GO_COOKIE_NAME.
    scheme, _, token = (websocket.headers.get("authorization") or "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    if websocket.headers.get("origin") != expected_origin:
        return None
    return websocket.cookies.get("sb_token")
