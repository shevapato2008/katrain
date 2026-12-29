import asyncio
import pytest
from types import SimpleNamespace

from katrain.vision.ipc import ConfirmedMove
from katrain.web.core.vision_pump import is_stale_illegal_change, route_vision_event, route_vision_attention


def _drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


class TestRouteVisionEvent:
    def test_dict_event_broadcast_to_all_clients(self):
        q1, q2, moves = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        evt = {"type": "setup_complete", "data": {}}
        route_vision_event(evt, [q1, q2], moves, bound=False)
        assert _drain(q1) == [evt] and _drain(q2) == [evt]
        assert moves.empty()

    def test_confirmed_move_routed_to_move_queue_when_bound(self):
        q1, moves = asyncio.Queue(), asyncio.Queue()
        mv = ConfirmedMove(col=3, row=4, color=1)
        route_vision_event(mv, [q1], moves, bound=True)
        assert _drain(moves) == [mv]
        assert q1.empty()

    def test_confirmed_move_dropped_when_not_bound(self):
        q1, moves = asyncio.Queue(), asyncio.Queue()
        route_vision_event(ConfirmedMove(col=3, row=4, color=1), [q1], moves, bound=False)
        assert moves.empty() and q1.empty()


def test_illegal_change_routes_vision_row_col_points_to_attention_once_bound():
    class Attention:
        def __init__(self):
            self.shown = []
            self.cleared = []

        def show_attention(self, points, source):
            self.shown.append((points, source))

        def clear_attention(self, source):
            self.cleared.append(source)

    attention = Attention()
    evt = {"type": "illegal_change", "data": {"positions": [[18, 4, 1]], "missing": [[0, 5, 2]]}}
    route_vision_attention(evt, attention, bound=False)
    assert attention.shown == []
    route_vision_attention(evt, attention, bound=True)
    assert attention.shown == [([(18, 4), (0, 5)], "vision")]
    route_vision_attention({"type": "synced"}, attention, bound=True)
    assert attention.cleared == ["vision"]


def test_accepted_first_stone_does_not_become_a_late_mismatch():
    # The Golaxy tunnel has accepted Q4 (core 15,3), while vision still compares
    # its (top-origin) frame against the old empty board for one more frame.
    state = {"board_size": [19, 19], "stones": [["B", [15, 3], None, 1]]}
    event = {"type": "illegal_change", "data": {"positions": [(15, 15, 1)], "missing": []}}
    assert is_stale_illegal_change(event, state)


def test_real_vision_mismatches_are_not_suppressed():
    state = {"board_size": [19, 19], "stones": [["B", [15, 3], None, 1]]}
    for event in (
        {"type": "illegal_change", "data": {"positions": [(15, 15, 2)], "missing": []}},
        {"type": "illegal_change", "data": {"positions": [(15, 14, 1)], "missing": []}},
        {"type": "illegal_change", "data": {"positions": [(15, 15, 1)], "missing": [(3, 3, 2)]}},
    ):
        assert not is_stale_illegal_change(event, state)


def test_late_first_stone_mismatch_reaches_neither_popup_nor_led():
    from katrain.web.server import _vision_event_pump

    event = {"type": "illegal_change", "data": {"positions": [(15, 15, 1)], "missing": []}}
    state = {"board_size": [19, 19], "stones": [["B", [15, 3], None, 1]]}
    client = asyncio.Queue()
    shown = []
    polled = asyncio.Event()

    class Vision:
        bound_session_id = "game-1"
        events = [event]

        def poll_events(self):
            events, self.events = self.events, []
            polled.set()
            return events

    app = SimpleNamespace(
        state=SimpleNamespace(
            vision=Vision(),
            session_manager=SimpleNamespace(get_session=lambda _id: SimpleNamespace(last_state=state)),
            vision_ws_clients={"client": client},
            vision_move_queue=asyncio.Queue(),
            physical_play=SimpleNamespace(show_attention=lambda *args, **kwargs: shown.append((args, kwargs))),
        )
    )

    async def run_once():
        task = asyncio.create_task(_vision_event_pump(app))
        await asyncio.wait_for(polled.wait(), timeout=1)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run_once())
    assert client.empty()
    assert shown == []


@pytest.mark.parametrize("rejected", [False, True])
def test_slow_confirmation_pump_before_poller_and_authority_flush_before_release(rejected):
    import logging
    from unittest.mock import AsyncMock
    from tests.platforms.test_gateway import bound_vision_gateway
    from tests.test_vision.test_worker_commands import _run_real_detector_confirmation
    from katrain.vision.ipc import CommandType
    from katrain.web.server import _handle_confirmed_move, _vision_event_pump

    async def run():
        app, session, vision, orch, pm, adapter, ctx = bound_vision_gateway()
        worker = _run_real_detector_confirmation(
            "inprocess",
            0.68,
            5,
            binding_epoch=vision.binding_epoch,
            expected_revision=vision.expected_revision,
        )
        # A corner occlusion does not convert the owned point into a mismatch on reacquire.
        lost = worker._sync.update(None, board_detected=False)
        recovered = worker._sync.update(worker._last_stable_board)
        assert [event.type.value for event in lost + recovered] == ["board_lost", "board_reacquired"]
        for event in lost + recovered:
            worker._event_queue.put({"type": event.type.value, "data": event.data})
        vision._worker = worker
        if rejected:
            adapter.submit_move = AsyncMock(return_value=False)
        client = asyncio.Queue()
        shown = []
        orch.show_attention = lambda *args, **kwargs: shown.append((args, kwargs))
        app.state.vision = vision
        app.state.vision_ws_clients = {"client": client}
        app.state.vision_move_queue = asyncio.Queue()
        polled = asyncio.Event()
        poll = vision.poll_events

        def poll_and_signal():
            events = poll()
            polled.set()
            return events

        vision.poll_events = poll_and_signal
        pump = asyncio.create_task(_vision_event_pump(app))
        await polled.wait()  # force the independently scheduled pump to consume dicts first
        pump.cancel()
        try:
            await pump
        except asyncio.CancelledError:
            pass
        assert not [event for event in list(client._queue) if event["type"] == "illegal_change"]
        assert shown == []
        move = vision.get_confirmed_move()
        assert move is not None
        await _handle_confirmed_move(app, vision, "s", move, logging.getLogger(__name__))
        commands = list(worker._cmd_queue.queue)
        assert [cmd.action for cmd in commands][-2:] == [
            CommandType.SET_EXPECTED_BOARD,
            CommandType.RELEASE_CONFIRMED_MOVE,
        ]
        worker._drain_commands()
        assert not worker._sync.has_confirmed_move
        matched = worker._last_stable_board
        events = worker._sync.update(matched)
        if rejected:
            assert len(events) == 1 and events[0].type.value == "illegal_change"
            assert events[0].data["actionable"] is True
            assert session.katrain.game.current_node.depth == 0
            worker._event_queue.put({"type": events[0].type.value, "data": events[0].data})
            polled.clear()
            pump = asyncio.create_task(_vision_event_pump(app))
            await polled.wait()
            pump.cancel()
            try:
                await pump
            except asyncio.CancelledError:
                pass
            mismatch = [event for event in list(client._queue) if event["type"] == "illegal_change"]
            assert len(mismatch) == 1
            assert mismatch[0]["data"]["positions"] == [(3, 3, 1)]
            assert shown == [(([(3, 3)],), {"source": "vision"})]
        else:
            assert any(event.type.value == "synced" for event in events)
            assert not any(event.type.value == "illegal_change" for event in events)
            assert session.katrain.game.current_node.depth == 1
        await orch.shutdown()

    asyncio.run(run())


def test_inprocess_adapter_event_notify_and_service_reapplies_on_start(monkeypatch):
    from unittest.mock import patch
    from katrain.vision.config_service import VisionServiceConfig
    from katrain.vision.service import VisionService
    from katrain.vision.worker_inprocess import InProcessAdapter

    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        adapter = InProcessAdapter({"board_size": 19}, camera=None)

    notifications = []
    adapter.set_event_notify(lambda: notifications.append("fired"))
    adapter._emit_event({"type": "move_pending", "data": {"row": 3, "col": 3}})
    assert notifications == ["fired"]
    assert adapter.get_event()["type"] == "move_pending"

    def broken_notify():
        raise RuntimeError("notify failed")

    adapter.set_event_notify(broken_notify)
    adapter._emit_event({"type": "setup_complete", "data": {}})
    assert adapter.get_event()["type"] == "setup_complete"

    service = VisionService(VisionServiceConfig(process_mode="inprocess"))
    called = []
    service.set_event_notify(lambda: called.append(True))

    # Subprocess-like worker lacking set_event_notify must not break VisionService.set_event_notify
    service._worker = SimpleNamespace(start=lambda: None)
    service.set_event_notify(lambda: called.append(True))

    monkeypatch.setattr(InProcessAdapter, "start", lambda self: None)
    with patch("katrain.vision.worker_inprocess.StoneDetector"):
        service.start()

    assert service._worker is not None
    service._worker._emit_event({"type": "synced", "data": {}})
    assert called == [True]


def test_vision_event_pump_wakes_immediately_on_notify_and_works_without_wake():
    import time
    from katrain.web.server import _notify_vision_pump, _vision_event_pump

    async def run():
        client = asyncio.Queue()
        polled = asyncio.Event()

        class Vision:
            bound_session_id = None

            def __init__(self):
                self.events = []

            def poll_events(self):
                events, self.events = self.events, []
                polled.set()
                return events

        vision = Vision()
        app = SimpleNamespace(
            state=SimpleNamespace(
                vision=vision,
                vision_ws_clients={"client": client},
                vision_move_queue=asyncio.Queue(),
                vision_pump_wake=asyncio.Event(),
                vision_pump_loop=asyncio.get_running_loop(),
            )
        )
        pump = asyncio.create_task(_vision_event_pump(app))
        try:
            await asyncio.wait_for(polled.wait(), timeout=1.0)
            await asyncio.sleep(0.01)  # pump is now blocked in wake.wait(timeout=0.1)

            evt = {"type": "setup_progress", "data": {"matched": 1, "total": 2}}
            vision.events.append(evt)
            t0 = time.monotonic()
            await asyncio.to_thread(_notify_vision_pump, app)
            received = await asyncio.wait_for(client.get(), timeout=0.05)
            elapsed = time.monotonic() - t0
            assert received == evt
            assert elapsed < 0.05
        finally:
            pump.cancel()
            try:
                await pump
            except asyncio.CancelledError:
                pass

    asyncio.run(run())


def test_ws_vision_nonblocking_push_filtered_status_and_ping_pong():
    import time
    from fastapi.testclient import TestClient
    from katrain.web.server import create_app

    app = create_app(enable_engine=False)

    class FakeVision:
        enabled = True
        camera_status = "connected"
        pose_lock_status = "unlocked"
        sync_state = "unbound"
        bound_session_id = None
        _latest_status = SimpleNamespace(recognition_ready=False)

        def __init__(self):
            self.loop = None

        def refresh_status(self):
            try:
                self.loop = asyncio.get_running_loop()
            except RuntimeError:
                pass

    class FakeLed:
        def __init__(self):
            self.connected = False

        def is_board_connected(self):
            return self.connected

    fake_vision = FakeVision()
    fake_led = FakeLed()
    app.state.vision = fake_vision
    app.state.led = fake_led
    app.state.vision_ws_clients = {}
    app.state.hardware_recovery_gate = None

    client = TestClient(app)
    with client.websocket_connect("/ws/vision") as ws:
        initial = ws.receive_json()
        assert initial == {
            "type": "vision_status",
            "data": {
                "camera_connected": True,
                "pose_locked": False,
                "sync_state": "unbound",
                "bound_session_id": None,
                "recognition_ready": False,
                "led_connected": False,
            },
        }
        assert fake_vision.loop is not None
        assert len(app.state.vision_ws_clients) == 1
        ws_queue = next(iter(app.state.vision_ws_clients.values()))

        # Push an event without client sending anything -> sender must wake in < 0.05s
        evt = {"type": "move_pending", "data": {"row": 3, "col": 15, "color": 1}}
        t0 = time.monotonic()
        fake_vision.loop.call_soon_threadsafe(ws_queue.put_nowait, evt)
        pushed = ws.receive_json()
        elapsed = time.monotonic() - t0
        assert pushed == evt
        assert elapsed < 0.05

        # Unexpected non-dict JSON frames must not crash receiver; ping still yields pong without redundant vision_status
        ws.send_json([1, 2, 3])
        ws.send_json("unexpected-string")
        ws.send_json(42)
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

        # Another ping with unchanged status -> immediate pong and NO duplicate vision_status
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

        # Meaningful field changes DO emit updated vision_status
        changes = [
            ("pose_lock_status", "locked", {"pose_locked": True}),
            ("sync_state", "synced", {"sync_state": "synced"}),
            ("bound_session_id", "sess-42", {"bound_session_id": "sess-42"}),
            ("recognition_ready", True, {"recognition_ready": True}),
            ("camera_status", "disconnected", {"camera_connected": False}),
            ("led_connected", True, {"led_connected": True}),
        ]
        for attr, val, expected_patch in changes:
            if attr == "recognition_ready":
                fake_vision._latest_status.recognition_ready = val
            elif attr == "led_connected":
                fake_led.connected = val
            else:
                setattr(fake_vision, attr, val)
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}
            status_msg = ws.receive_json()
            assert status_msg["type"] == "vision_status"
            for k, v in expected_patch.items():
                assert status_msg["data"][k] == v

    assert app.state.vision_ws_clients == {}


def test_ws_vision_logs_unexpected_receiver_error_instead_of_swallowing(caplog):
    import logging
    from starlette.routing import WebSocketRoute
    from katrain.web.server import create_app

    app = create_app(enable_engine=False)
    app.state.vision = SimpleNamespace(
        camera_status="connected",
        pose_lock_status="locked",
        sync_state="synced",
        bound_session_id=None,
        _latest_status=SimpleNamespace(recognition_ready=True),
        refresh_status=lambda: None,
    )
    app.state.vision_ws_clients = {}
    app.state.hardware_recovery_gate = None

    ws_route = next(r for r in app.routes if isinstance(r, WebSocketRoute) and r.path == "/ws/vision")

    class BrokenSocket:
        def __init__(self):
            self.sent = []

        async def accept(self):
            return None

        async def send_json(self, data):
            self.sent.append(data)

        async def receive_json(self):
            raise RuntimeError("boom-ws-read")

    sock = BrokenSocket()
    with caplog.at_level(logging.WARNING, logger="katrain_web.vision"):
        asyncio.run(ws_route.endpoint(sock))

    assert any("boom-ws-read" in rec.message for rec in caplog.records)
    assert app.state.vision_ws_clients == {}


def test_vision_event_pump_same_turn_wake_and_cancel_exits_with_cancelled_error():
    from katrain.web.server import _vision_event_pump

    async def run():
        loop = asyncio.get_running_loop()
        for idx in range(20):
            wake = asyncio.Event()
            polled = asyncio.Event()

            class Vision:
                bound_session_id = None

                def poll_events(self):
                    polled.set()
                    return []

            app = SimpleNamespace(
                state=SimpleNamespace(
                    vision=Vision(),
                    vision_ws_clients={},
                    vision_move_queue=asyncio.Queue(),
                    vision_pump_wake=wake,
                )
            )
            pump_task = asyncio.create_task(_vision_event_pump(app))
            try:
                await asyncio.wait_for(polled.wait(), timeout=0.5)
                await asyncio.sleep(0.01)  # pump is blocked on wake.wait()
                delay = idx % 4
                wake.set()
                if delay == 0:
                    pump_task.cancel()
                else:

                    def _cancel_after(remaining: int, task=pump_task):
                        if remaining == 0:
                            task.cancel()
                        else:
                            loop.call_soon(_cancel_after, remaining - 1)

                    loop.call_soon(_cancel_after, delay - 1)
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(pump_task), timeout=0.5)
                assert pump_task.done() and pump_task.cancelled()
            finally:
                if not pump_task.done():
                    pump_task.cancel()
                    await asyncio.wait({pump_task}, timeout=0.2)

    asyncio.run(run())


def test_ws_vision_disconnect_same_turn_as_queue_put_does_not_hang_or_send():
    from fastapi import WebSocketDisconnect
    from starlette.routing import WebSocketRoute
    from katrain.web.server import create_app

    app = create_app(enable_engine=False)
    app.state.vision = SimpleNamespace(
        camera_status="connected",
        pose_lock_status="locked",
        sync_state="synced",
        bound_session_id=None,
        _latest_status=SimpleNamespace(recognition_ready=True),
        refresh_status=lambda: None,
    )
    app.state.vision_ws_clients = {}
    app.state.hardware_recovery_gate = None
    ws_route = next(r for r in app.routes if isinstance(r, WebSocketRoute) and r.path == "/ws/vision")

    async def run():
        loop = asyncio.get_running_loop()
        for idx in range(12):
            connected = asyncio.Event()
            sent = []
            disconnected = False
            disconnect_fut = None

            class FakeSocket:
                async def accept(self):
                    return None

                async def send_json(self, data):
                    sent.append((data.get("type"), disconnected))
                    if len(sent) == 1:
                        connected.set()

                async def receive_json(self):
                    nonlocal disconnect_fut, disconnected
                    disconnect_fut = loop.create_future()
                    await disconnect_fut
                    disconnected = True
                    raise WebSocketDisconnect(code=1000)

            sock = FakeSocket()
            ws_task = asyncio.create_task(ws_route.endpoint(sock))
            try:
                await asyncio.wait_for(connected.wait(), timeout=0.5)
                await asyncio.sleep(0.01)  # _sender is blocked in queue.get()
                queue = next(iter(app.state.vision_ws_clients.values()))
                delay = idx % 3
                disconnect_fut.set_result(None)
                evt = {"type": "move_pending", "data": {"row": 3, "col": 3, "color": 1}}
                if delay == 0:
                    queue.put_nowait(evt)
                else:

                    def _put_after(remaining: int, q=queue, payload=evt):
                        if remaining == 0:
                            q.put_nowait(payload)
                        else:
                            loop.call_soon(_put_after, remaining - 1)

                    loop.call_soon(_put_after, delay - 1)
                await asyncio.wait_for(asyncio.shield(ws_task), timeout=0.5)
                assert ws_task.done()
                assert sent == [("vision_status", False)]
                assert app.state.vision_ws_clients == {}
            finally:
                if not ws_task.done():
                    ws_task.cancel()
                    await asyncio.wait({ws_task}, timeout=0.2)

    asyncio.run(run())
