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


async def test_report_hints_stay_off_during_recalibration_with_a_saved_geometry(monkeypatch):
    import asyncio
    import hashlib
    from types import SimpleNamespace

    from katrain.web.api.v1.endpoints import hint

    geometry = object()
    sgf_content = "(;SZ[19])"
    calibrating = True
    calls = []

    def record_begin(*_):
        calls.append("begin")
        return object()

    async def load_analysis(*_):
        nonlocal calibrating
        await asyncio.sleep(0)
        calibrating = True
        return {
            "status": "completed",
            "parameters_valid": True,
            "sgf_sha256": hashlib.sha256(sgf_content.encode()).hexdigest(),
            "moves": [{"move_number": 0, "winrate": 0.5, "score_lead": 0, "top_moves": [{"move": "D10"}]}],
        }

    async def load_album(*_, **_kwargs):
        return {"sgf_content": sgf_content}

    async def test_delivery(_request, _intent, _points, position_is_current, *, report):
        assert report
        calls.append("deliver")
        return position_is_current()

    state = SimpleNamespace(
        geometry=geometry,
        geometry_calibration=SimpleNamespace(board_operation_in_progress=lambda: calibrating),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    source = SimpleNamespace(kind="professional", report_id=123, move_number=0, lease=object())
    monkeypatch.setattr(hint, "begin_hint", record_begin)
    monkeypatch.setattr(hint.kifu, "get_kifu_analysis", load_analysis)
    monkeypatch.setattr(hint.kifu, "get_kifu_album", load_album)
    monkeypatch.setattr(hint, "matching_hint_geometry", lambda *_: True)
    monkeypatch.setattr(hint, "_saved_position", lambda *_: ((19, 19), set()))
    monkeypatch.setattr(hint, "guard_user_has_no_pending_ranked_game", lambda *_: None)
    monkeypatch.setattr(hint, "deliver_hint", test_delivery)

    assert await hint._report_hint(request, source, object(), None, None) is False
    assert calls == []

    calibrating = False
    assert await hint._report_hint(request, source, object(), None, None) is False
    assert calls == ["begin", "deliver"]


def test_new_revision_synchronously_revokes_the_submitted_owner(monkeypatch):
    from types import SimpleNamespace

    from katrain.web.api.v1.endpoints import ranked_hints

    revoked = []
    orchestrator = SimpleNamespace(revoke_ranked_hint=lambda *, owner: revoked.append(owner))
    state = SimpleNamespace(physical_play=orchestrator)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    user = SimpleNamespace(id=12)
    channel = uuid4()
    monkeypatch.setattr(ranked_hints, "hint_transport_allowed", lambda _: True)
    monkeypatch.setattr(ranked_hints, "strict_box_sso_enabled", lambda: False)

    first_lease = ranked_hints.HintLease(channel=channel, revision=1)
    first = ranked_hints.begin_hint(request, user, first_lease, ("personal", 123))
    state.hint_intents.prepare(first)
    second_lease = ranked_hints.HintLease(channel=channel, revision=2)

    second = ranked_hints.begin_hint(request, user, second_lease, ("professional", 456))

    assert revoked == [first.owner]
    assert state.hint_intents.current(second)
    assert ranked_hints.begin_hint(request, user, first_lease, ("personal", 123)) is None
    assert revoked == [first.owner]
