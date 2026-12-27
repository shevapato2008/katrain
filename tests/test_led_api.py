"""HTTP-layer tests for the LED endpoints (web env). No serial/board required."""

import importlib.util
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI
from fastapi.testclient import TestClient

# The endpoint is a leaf module. Loading it directly keeps this HTTP test from
# importing katrain.web.__init__, which eagerly starts the desktop i18n stack.
_led_endpoint_spec = importlib.util.spec_from_file_location(
    "test_led_api_leaf",
    Path(__file__).resolve().parents[1] / "katrain" / "web" / "api" / "v1" / "endpoints" / "led.py",
)
assert _led_endpoint_spec is not None and _led_endpoint_spec.loader is not None
led = importlib.util.module_from_spec(_led_endpoint_spec)
sys.modules[_led_endpoint_spec.name] = led
_led_endpoint_spec.loader.exec_module(led)


class FakeLed:
    def __init__(self, connected=True, board_connected=True):
        self._connected = connected
        self.board_connected = board_connected
        self.calls = []
        self.last_errors = []

    def set_points(self, points, *, strict=False):
        self.calls.append(("set_points", points, strict))
        return {"ok": True, "connected": self._connected, "shown_at": None, "errors": []}

    def clear(self, *, strict=False):
        self.calls.append(("clear", strict))
        return {"ok": True, "connected": self._connected, "shown_at": None, "errors": []}

    def is_connected(self):
        return self._connected

    def board_status(self):
        return {"connected": self.board_connected, "board_link": None, "cc": None, "ack": None}


def _client(led_obj, vision=None):
    app = FastAPI()
    app.include_router(led.router, prefix="/led")
    if led_obj is not None:
        app.state.led = led_obj
    if vision is not None:
        app.state.vision = vision
    return TestClient(app)


class FakeVision:
    def __init__(self):
        self.lit = []

    def set_lit_points(self, points, *, mask_points=None):
        self.lit.append((points, mask_points))


class TestLedEndpoints:
    def test_guidance_points_and_clear_are_reported_to_vision(self):
        vision = FakeVision()
        c = _client(FakeLed(), vision)
        assert c.post("/led/point", json={"row": 3, "col": 4, "color": "black"}).status_code == 200
        assert (
            c.post(
                "/led/points",
                json={
                    "points": [
                        {"row": 8, "col": 9, "color": "white"},
                        {"row": 6, "col": 7, "color": "remove"},
                    ]
                },
            ).status_code
            == 200
        )
        assert c.post("/led/clear").status_code == 200
        assert vision.lit == [
            ([(3, 4)], []),
            ([(8, 9), (6, 7)], [(6, 7)]),
            ([], []),
        ]

    def test_point(self):
        fake = FakeLed()
        c = _client(fake)
        r = c.post("/led/point", json={"row": 3, "col": 3, "color": "black"})
        assert r.status_code == 200 and r.json()["ok"] is True
        assert fake.calls[0] == ("set_points", [{"row": 3, "col": 3, "color": "black"}], False)

    def test_points(self):
        fake = FakeLed()
        c = _client(fake)
        r = c.post("/led/points", json={"points": [{"row": 0, "col": 0, "color": "remove"}]})
        assert r.status_code == 200
        assert fake.calls[0][2] is False  # UI path is non-strict

    def test_clear_and_status(self):
        fake = FakeLed()
        c = _client(fake)
        assert c.post("/led/clear").status_code == 200
        assert c.get("/led/status").json() == {
            "connected": True,
            "transport_connected": True,
            "board_link": None,
            "cc": None,
            "ack": None,
            "last_errors": [],
        }

    @pytest.mark.parametrize("board_connected", [True, False, None])
    def test_status_reports_board_a_independently_of_transport(self, board_connected):
        fake = FakeLed(board_connected=board_connected)
        body = _client(fake).get("/led/status").json()
        assert body["connected"] is board_connected
        assert body["transport_connected"] is True
        assert fake.calls == []

    def test_404_when_not_enabled(self):
        c = _client(None)
        assert c.post("/led/clear").status_code == 404

    def test_422_out_of_range(self):
        c = _client(FakeLed())
        assert c.post("/led/point", json={"row": 19, "col": 0, "color": "black"}).status_code == 422

    def test_hint_color_accepted(self):
        fake = FakeLed()
        c = _client(fake)
        r = c.post("/led/point", json={"row": 9, "col": 9, "color": "hint"})
        assert r.status_code == 200
        assert fake.calls[0] == ("set_points", [{"row": 9, "col": 9, "color": "hint"}], False)

    def test_guidance_returns_led_guidance_state_without_changing_status(self):
        fake = FakeLed()
        expected = {
            "points": [{"row": 15, "col": 3, "color": "white"}],
            "shown_revision": 4,
            "shown_at": 123.5,
            "connected": True,
        }
        fake.guidance_state = lambda: expected
        c = _client(fake)
        assert c.get("/led/guidance").json() == expected
        assert c.get("/led/status").json() == {
            "connected": True,
            "transport_connected": True,
            "board_link": None,
            "cc": None,
            "ack": None,
            "last_errors": [],
        }

    def test_status_merges_board_identity_when_supported(self):
        fake = FakeLed(board_connected=False)
        fake.board_status = lambda: {"connected": False, "board_link": "UP", "cc": "RD", "ack": "OK"}
        fake.board_identity = lambda: {
            "expected_board": "go",
            "detected_board": "chess",
            "board_source": "hardware",
            "board_matched": False,
        }
        assert _client(fake).get("/led/status").json() == {
            "connected": False,
            "board_link": "UP",
            "cc": "RD",
            "ack": "OK",
            "expected_board": "go",
            "detected_board": "chess",
            "board_source": "hardware",
            "board_matched": False,
            "transport_connected": True,
            "last_errors": [],
        }

    def test_mismatch_blocked_set_points_skips_vision_notification(self):
        class BlockedLed(FakeLed):
            def set_points(self, points, *, strict=False):
                self.calls.append(("set_points", points, strict))
                return {"ok": False, "connected": False, "shown_at": None, "errors": ["board_mismatch"]}

        vision = FakeVision()
        c = _client(BlockedLed(connected=True, board_connected=False), vision)
        r1 = c.post("/led/point", json={"row": 3, "col": 4, "color": "black"})
        r2 = c.post("/led/points", json={"points": [{"row": 8, "col": 9, "color": "white"}]})
        assert r1.status_code == 200 and r1.json()["errors"] == ["board_mismatch"]
        assert r2.status_code == 200 and r2.json()["errors"] == ["board_mismatch"]
        assert vision.lit == []
