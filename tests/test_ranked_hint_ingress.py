from uuid import uuid4

from katrain.web.core import ranked_hint_ingress


def test_dismiss_before_async_show_invalidates_that_revision():
    registry = ranked_hint_ingress.HintIntents()
    channel = 42, uuid4()
    source = ("personal", 123)
    assert registry.dismiss(channel, 1) == (*channel, 1)
    assert registry.begin(channel, 1, source) is None
    current = registry.begin(channel, 2, source)
    assert current is not None
    assert registry.current(current)
    assert registry.dismiss(channel, 1) == (*channel, 1)
    assert registry.current(current)


def test_new_revision_replaces_same_source_only():
    registry = ranked_hint_ingress.HintIntents()
    channel = 42, uuid4()
    source = ("live", "session", "game")
    first = registry.begin(channel, 1, source)
    assert registry.prepare(first) is None
    second = registry.begin(channel, 2, source)
    assert not registry.current(first)
    assert registry.prepare(second) == first.owner

    other = registry.begin(channel, 3, ("live", "other", "game"))
    assert registry.prepare(other) is None
    assert registry.begin((43, channel[1]), 1, source).owner != first.owner


def test_untyped_points_are_rejected():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from katrain.web.api.v1.endpoints import hint

    app = FastAPI()
    app.include_router(hint.router, prefix="/hint")
    response = TestClient(app).post("/hint/show", json={"points": [[3, 15]]})
    assert response.status_code in (401, 422)
