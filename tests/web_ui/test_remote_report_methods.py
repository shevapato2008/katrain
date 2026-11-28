"""RemoteAPIClient Report and delete methods use the server API contract."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

from katrain.web.core.remote_client import RemoteAPIClient


def _client_with_capture():
    client = RemoteAPIClient(base_url="http://up", device_id="test-dev")
    calls = []

    async def fake_request(method, path, *, json=None, params=None, auth=True):
        calls.append({"method": method, "path": path, "json": json, "params": params, "auth": auth})
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json = MagicMock(return_value={"ok": True})
        return response

    client._request = AsyncMock(side_effect=fake_request)
    return client, calls


@pytest.mark.asyncio
async def test_report_and_delete_methods_forward_paths_payloads_and_auth():
    client, calls = _client_with_capture()
    payload = {"user_game_id": "g1", "report_type": "deep", "force": True}

    assert await client.list_reports() == {"ok": True}
    assert await client.get_report_summary() == {"ok": True}
    assert await client.get_report(7) == {"ok": True}
    assert await client.create_report(payload) == {"ok": True}
    assert await client.retry_report(7) == {"ok": True}
    assert await client.get_report_moves(7) == {"ok": True}
    assert await client.delete_user_game("g1") == {"ok": True}

    assert calls == [
        {"method": "GET", "path": "/api/v1/reports/", "json": None, "params": None, "auth": True},
        {"method": "GET", "path": "/api/v1/reports/summary", "json": None, "params": None, "auth": True},
        {"method": "GET", "path": "/api/v1/reports/7", "json": None, "params": None, "auth": True},
        {"method": "POST", "path": "/api/v1/reports/", "json": payload, "params": None, "auth": True},
        {"method": "POST", "path": "/api/v1/reports/7/retry", "json": None, "params": None, "auth": True},
        {"method": "GET", "path": "/api/v1/reports/7/moves", "json": None, "params": None, "auth": True},
        {"method": "DELETE", "path": "/api/v1/user-games/g1", "json": None, "params": None, "auth": True},
    ]

    await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,body",
    [
        ("/api/v1/reports/", {"user_game_id": "g1", "report_type": "deep", "force": True}),
        ("/api/v1/reports/7/retry", {"quote_token": "quote", "idempotency_key": "retry"}),
    ],
)
async def test_board_proxies_report_game_busy_as_409(path, body):
    from katrain.web.api.v1.endpoints import reports
    from katrain.web.api.v1.endpoints.auth import require_writable_user
    from katrain.web.core.repository import RepositoryDispatcher

    detail = {"detail": {"code": "report_game_busy"}}
    remote = RemoteAPIClient(base_url="http://up", device_id="test-dev")
    remote.set_tokens("token", user_id=1)
    await remote._client.aclose()

    def refuse(request):
        assert request.url.path == path
        assert request.headers["authorization"] == "Bearer token"
        return httpx.Response(409, json=detail)

    remote._client = httpx.AsyncClient(base_url="http://up", transport=httpx.MockTransport(refuse))
    app = FastAPI()
    app.include_router(reports.router, prefix="/api/v1/reports")
    app.state.repository_dispatcher = RepositoryDispatcher(
        SimpleNamespace(is_online=True), None, None, None, None, remote_client=remote
    )
    app.dependency_overrides[require_writable_user] = lambda: SimpleNamespace(id=1)
    app.dependency_overrides[reports.get_report_db] = lambda: None

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(path, json=body)
    finally:
        await remote.close()

    assert response.status_code == 409
    assert response.json() == detail
