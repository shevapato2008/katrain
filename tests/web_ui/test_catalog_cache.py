"""K3: catalog GETs get Cache-Control + weak ETag; If-None-Match → 304; /assets untouched."""

import pytest
from fastapi import FastAPI, Response
from httpx import ASGITransport, AsyncClient

from katrain.web.core.catalog_cache import CATALOG_CACHE_CONTROL, add_catalog_cache_middleware


def _stub_app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/v1/tutorials/categories")
    async def categories():
        return [{"category": "joseki"}]

    @app.get("/api/v1/tutorials/assets/{p:path}")
    async def asset(p: str):
        return Response(content=b"\x00\x01", media_type="video/mp4")

    add_catalog_cache_middleware(app)
    return app


async def _get(app, path, headers=None):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        return await ac.get(path, headers=headers or {})


@pytest.mark.asyncio
async def test_catalog_gets_cache_control_and_weak_etag():
    resp = await _get(_stub_app(), "/api/v1/tutorials/categories")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == CATALOG_CACHE_CONTROL
    assert resp.headers["etag"].startswith('W/"')
    assert resp.json() == [{"category": "joseki"}]


@pytest.mark.asyncio
async def test_if_none_match_returns_304():
    app = _stub_app()
    etag = (await _get(app, "/api/v1/tutorials/categories")).headers["etag"]
    again = await _get(app, "/api/v1/tutorials/categories", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.headers["etag"] == etag
    assert again.content == b""


@pytest.mark.asyncio
async def test_assets_path_not_touched():
    resp = await _get(_stub_app(), "/api/v1/tutorials/assets/x/y.mp4")
    assert "etag" not in {k.lower() for k in resp.headers}


@pytest.mark.asyncio
async def test_non_catalog_routes_bypass_base_http_middleware_zero_overhead():
    from katrain.web.core.catalog_cache import CatalogCacheMiddleware

    calls = []

    async def inner_app(scope, receive, send):
        calls.append((scope["type"], scope.get("method"), scope.get("path"), receive, send))
        if scope["type"] == "http":
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

    app = FastAPI()
    add_catalog_cache_middleware(app)
    assert any(getattr(m, "cls", None) is CatalogCacheMiddleware for m in app.user_middleware)

    mw = CatalogCacheMiddleware(inner_app)

    async def orig_receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    sent = []

    async def orig_send(msg):
        sent.append(msg)

    for scope in (
        {"type": "http", "method": "POST", "path": "/api/v1/led/points", "headers": []},
        {"type": "http", "method": "GET", "path": "/api/v1/tutorials/assets/video.mp4", "headers": []},
        {"type": "websocket", "path": "/ws/vision"},
    ):
        await mw(scope, orig_receive, orig_send)
        assert calls[-1][3] is orig_receive
        assert calls[-1][4] is orig_send


@pytest.mark.asyncio
async def test_if_none_match_handles_comma_lists_wildcard_and_preserves_vary_on_304():
    app = FastAPI()

    @app.get("/api/v1/tutorials/categories")
    async def categories():
        return Response(
            content=b'[{"category":"joseki"}]',
            media_type="application/json",
            headers={"Vary": "Accept-Encoding", "X-Custom-Header": "kept"},
        )

    add_catalog_cache_middleware(app)
    first = await _get(app, "/api/v1/tutorials/categories")
    etag = first.headers["etag"]

    multi = await _get(
        app,
        "/api/v1/tutorials/categories",
        headers={"If-None-Match": f'"other", {etag}'},
    )
    assert multi.status_code == 304
    assert multi.headers["etag"] == etag
    assert multi.headers["vary"] == "Accept-Encoding"
    assert multi.headers["x-custom-header"] == "kept"
    assert "content-type" not in {k.lower() for k in multi.headers}

    wildcard = await _get(app, "/api/v1/tutorials/categories", headers={"If-None-Match": "*"})
    assert wildcard.status_code == 304
