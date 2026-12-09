"""Source-station caching for tutorial *catalog* (read-only JSON) endpoints.

Adds `Cache-Control` + a weak `ETag` to `GET /api/v1/tutorials/*` JSON responses
(excludes `/assets/*`, which already carry their own long TTL + 302) and answers
`If-None-Match` with 304. Lets an edge/CDN cache the catalog so a large fleet does
not hammer the source DB. Media keeps its own immutable-leaning long TTL.
"""

import hashlib
import os

from fastapi import FastAPI
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Catalog changes rarely; short TTL + SWR lets edges serve stale while revalidating.
_MAX_AGE = int(os.getenv("KATRAIN_TUTORIAL_CATALOG_MAX_AGE", "300"))
CATALOG_CACHE_CONTROL = f"public, max-age={_MAX_AGE}, stale-while-revalidate=86400"


def _is_catalog_scope(scope: Scope) -> bool:
    if scope.get("type") != "http" or scope.get("method") != "GET":
        return False
    path = scope.get("path") or ""
    return path.startswith("/api/v1/tutorials/") and "/assets/" not in path


def _set_header(headers: list[tuple[bytes, bytes]], name: bytes, value: bytes) -> list[tuple[bytes, bytes]]:
    lower_name = name.lower()
    filtered = [(k, v) for k, v in headers if k.lower() != lower_name]
    filtered.append((name, value))
    return filtered


def _if_none_match_matches(header_value: str | None, etag: str) -> bool:
    if not header_value:
        return False
    stripped = header_value.strip()
    if stripped == "*":
        return True
    weak_target = etag[2:] if etag.startswith("W/") else etag
    for raw_tag in header_value.split(","):
        tag = raw_tag.strip()
        if not tag:
            continue
        if tag == "*" or tag == etag:
            return True
        if (tag[2:] if tag.startswith("W/") else tag) == weak_target:
            return True
    return False


_STRIPPED_304_HEADERS = frozenset({b"etag", b"cache-control", b"content-length", b"content-type", b"content-encoding"})


class CatalogCacheMiddleware:
    """Pure ASGI middleware that only intercepts tutorial catalog GET JSON responses.

    Non-catalog routes (including /api/v1/led/points, /api/v1/vision/*, POSTs, and WebSockets)
    pass through with zero stream wrapping or task overhead.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not _is_catalog_scope(scope):
            await self.app(scope, receive, send)
            return

        start_message: Message | None = None
        passthrough = False
        body_chunks: list[bytes] = []
        if_none_match = Headers(scope=scope).get("if-none-match")

        async def _capture_send(message: Message) -> None:
            nonlocal start_message, passthrough
            if passthrough:
                await send(message)
                return

            msg_type = message["type"]
            if msg_type == "http.response.start":
                status = message.get("status", 200)
                if status != 200:
                    passthrough = True
                    await send(message)
                    return
                start_message = message
                return

            if msg_type == "http.response.body":
                body_chunks.append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                body = b"".join(body_chunks)
                etag = 'W/"' + hashlib.sha256(body).hexdigest()[:32] + '"'
                headers = list((start_message or {}).get("headers") or [])
                if _if_none_match_matches(if_none_match, etag):
                    headers_304 = [(k, v) for k, v in headers if k.lower() not in _STRIPPED_304_HEADERS]
                    headers_304.extend(
                        [
                            (b"etag", etag.encode("latin-1")),
                            (b"cache-control", CATALOG_CACHE_CONTROL.encode("latin-1")),
                        ]
                    )
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 304,
                            "headers": headers_304,
                        }
                    )
                    await send({"type": "http.response.body", "body": b""})
                    return

                headers = _set_header(headers, b"etag", etag.encode("latin-1"))
                headers = _set_header(headers, b"cache-control", CATALOG_CACHE_CONTROL.encode("latin-1"))
                headers = _set_header(headers, b"content-length", str(len(body)).encode("ascii"))
                await send({"type": "http.response.start", "status": 200, "headers": headers})
                await send({"type": "http.response.body", "body": body})
                return

            await send(message)

        await self.app(scope, receive, _capture_send)


def add_catalog_cache_middleware(app: FastAPI) -> None:
    app.add_middleware(CatalogCacheMiddleware)
