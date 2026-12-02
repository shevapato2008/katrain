"""HTTP-layer tests for the 摆谱 endpoints.

Runs in the web env (fastapi installed), e.g.:
    CI=true /opt/miniconda3/envs/py311_katago/bin/python -m pytest tests/test_baipu_api.py

Uses an isolated FastAPI app mounting only the baipu router, so no DB/config is
required. The /baipu/capture tests are added in P4.
"""

from pathlib import Path

import numpy as np
import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI
from fastapi.testclient import TestClient

from katrain.web.api.v1.endpoints import baipu
from katrain.vision.geometry_lock import GeometryLock


@pytest.fixture(scope="module")
def client():
    app = FastAPI()
    app.include_router(baipu.router, prefix="/baipu")
    return TestClient(app)


class TestBaipuLoad:
    def test_load_returns_canonical_steps(self, client):
        resp = client.post("/baipu/load", json={"sgf": "(;SZ[19];B[pd];W[dp])"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["board_size"] == 19
        assert len(body["steps"]) == 2
        s0 = body["steps"][0]
        assert s0["kind"] == "move" and s0["color"] == "B"
        assert (s0["row"], s0["col"]) == (3, 15)  # Q16, upper-right
        assert s0["removed"] == []
        assert s0["board_hash"]

    def test_load_returns_player_ranks(self, client):
        resp = client.post(
            "/baipu/load",
            json={"sgf": "(;SZ[19]PB[佐田笃史]PW[大西龙平]BR[七段]WR[七段];B[pd];W[dp])"},
        )
        assert resp.status_code == 200
        meta = resp.json()["meta"]
        assert meta["player_black"] == "佐田笃史"
        assert meta["player_white"] == "大西龙平"
        assert meta["player_black_rank"] == "七段"
        assert meta["player_white_rank"] == "七段"

    def test_load_capture_removed_coerced(self, client):
        resp = client.post("/baipu/load", json={"sgf": "(;SZ[19];W[aa];B[ba];B[ab])"})
        assert resp.status_code == 200
        last = resp.json()["steps"][-1]
        assert last["removed"] == [{"row": 0, "col": 0}]

    def test_missing_input_is_400(self, client):
        resp = client.post("/baipu/load", json={})
        assert resp.status_code == 400

    def test_bad_sgf_is_422(self, client):
        resp = client.post("/baipu/load", json={"sgf": "this is not sgf at all"})
        assert resp.status_code == 422


class _FakeLed:
    def clear(self, *, strict=False):
        return {"ok": True, "connected": True, "shown_at": None, "errors": []}

    def set_points(self, points, *, strict=False):
        return {"ok": True, "connected": True, "shown_at": 1.0, "errors": []}


class _FakeCapture:
    def __init__(self, out_dir):
        self.out_dir = Path(out_dir)

    def grab_fresh(self, after_ts=None, settle_ms=150.0):
        return np.zeros((4, 4, 3), np.uint8), 1, 2.0

    def capture_to(self, path, after_ts=None, settle_ms=150.0):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"jpg")
        return path, 7, 3.0


def _geo():
    return GeometryLock(
        corners=np.zeros((4, 2), np.float32),
        points=np.zeros((19, 19, 2), np.float32),
        xs=np.linspace(0, 949, 19).astype(np.float32),
        ys=np.linspace(0, 949, 19).astype(np.float32),
        M=np.eye(3),
        Minv=np.eye(3),
        out_size=950,
        baseline=np.zeros((19, 19, 3), np.float32),
    )


class TestBaipuCaptureEndpoint:
    def _client(self, tmp_path, capture=True, geometry=True, led=True, collect=True):
        app = FastAPI()
        app.include_router(baipu.router, prefix="/baipu")
        if capture:
            app.state.capture = _FakeCapture(tmp_path)
        if geometry:
            app.state.geometry = _geo()
        if led:
            app.state.led = _FakeLed()
        # 这组测的是**采集机**上的 /capture;上线态(开关没开)那一种单独测。
        app.state.baipu_collect = collect
        return TestClient(app)

    def test_404_without_capture(self, tmp_path):
        c = self._client(tmp_path, capture=False)
        r = c.post("/baipu/capture", json={"game_id": "g", "move_index": -1, "sgf": "(;SZ[19];B[pd])"})
        assert r.status_code == 404

    def test_404_when_capture_service_exists_but_collect_is_off(self, tmp_path):
        # 盒子为了几何标定总是带着 --capture-camera 起 ⇒ 采集服务在盒上恒在。
        # 上线版摆谱不拍照(Fan 2026-09-14):开关没开就当没有采集,一张帧都不许写。
        c = self._client(tmp_path, collect=False)
        r = c.post("/baipu/capture", json={"game_id": "g", "move_index": -1, "sgf": "(;SZ[19];B[pd])"})
        assert r.status_code == 404
        assert not (tmp_path / "g").exists()

    def test_mode_is_collect_only_with_capture_service_and_switch(self, tmp_path):
        assert self._client(tmp_path).get("/baipu/mode").json() == {"collect": True}
        assert self._client(tmp_path, collect=False).get("/baipu/mode").json() == {"collect": False}
        assert self._client(tmp_path, capture=False).get("/baipu/mode").json() == {"collect": False}

    def test_409_without_geometry(self, tmp_path):
        c = self._client(tmp_path, geometry=False)
        r = c.post("/baipu/capture", json={"game_id": "g", "move_index": -1, "sgf": "(;SZ[19];B[pd])"})
        assert r.status_code == 409

    def test_happy_initial_frame(self, tmp_path):
        c = self._client(tmp_path)
        r = c.post("/baipu/capture", json={"game_id": "g", "move_index": -1, "sgf": "(;SZ[19];B[pd];W[dp])"})
        assert r.status_code == 200
        assert r.json()["frame_kind"] == "initial_led"

    def test_move_index_out_of_range_returns_400(self, tmp_path):
        c = self._client(tmp_path)
        # SGF has 2 steps (indices 0,1); move_index 99 is out of range → 400, not 500.
        r = c.post("/baipu/capture", json={"game_id": "g", "move_index": 99, "sgf": "(;SZ[19];B[pd];W[dp])"})
        assert r.status_code == 400

    def test_operator_confirmation_does_not_invoke_classifier(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "katrain.vision.board_qa.classify_canonical",
            lambda *_args, **_kwargs: pytest.fail("classifier must not run during collection"),
        )
        c = self._client(tmp_path)
        r = c.post("/baipu/capture", json={"game_id": "g", "move_index": 0, "sgf": "(;SZ[19];B[pd];W[dp])"})
        assert r.status_code == 200
        assert r.json()["qa_status"] == "operator_confirmed"

    def test_capture_forwards_explicit_overwrite_existing(self, tmp_path, monkeypatch):
        captured = {}

        def fake_run_capture(**kwargs):
            captured.update(kwargs)
            return {"ok": True, "idempotent": False}

        monkeypatch.setattr("katrain.web.core.baipu_capture.run_capture", fake_run_capture)
        c = self._client(tmp_path)

        r = c.post(
            "/baipu/capture",
            json={
                "game_id": "g",
                "move_index": -1,
                "sgf": "(;SZ[19];B[pd];W[dp])",
                "overwrite_existing": True,
            },
        )

        assert r.status_code == 200
        assert captured["overwrite_existing"] is True

    def test_capture_response_carries_geometry_correction(self, tmp_path):
        import cv2

        xs = np.linspace(0, 949, 19).astype(np.float32)
        pts = np.zeros((19, 19, 2), np.float32)
        for r in range(19):
            for c in range(19):
                pts[r][c] = (xs[c], xs[r])

        class _FidGeo(GeometryLock):
            pass

        geo = GeometryLock(
            corners=np.zeros((4, 2), np.float32),
            points=pts,
            xs=xs,
            ys=xs,
            M=np.eye(3),
            Minv=np.eye(3),
            out_size=950,
            baseline=np.zeros((19, 19, 3), np.float32),
        )

        class _FidLed:
            def clear(self, *, strict=False):
                return {"ok": True, "shown_at": None}

            def set_rgb_points(self, points, *, strict=False):
                return {"ok": True, "shown_at": 5.0}

            def set_points(self, points, *, strict=False):
                return {"ok": True, "shown_at": 6.0}

        class _FidCap:
            def __init__(self, out_dir):
                self.out_dir = Path(out_dir)
                self.n = 0

            def grab_fresh(self, after_ts=None, settle_ms=150.0):
                self.n += 1
                img = np.zeros((950, 950, 3), np.uint8)
                if self.n % 2 == 0:
                    for r in (0, 18):
                        for c in (0, 18):
                            cv2.circle(img, (int(pts[r][c][0]), int(pts[r][c][1])), 6, (0, 200, 0), -1)
                    for r in (3, 9, 15):
                        for c in (3, 9, 15):
                            cv2.circle(img, (int(pts[r][c][0]), int(pts[r][c][1])), 6, (0, 200, 0), -1)
                return img, self.n, float(self.n)

            def capture_to(self, path, after_ts=None, settle_ms=150.0):
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                cv2.imwrite(path, np.zeros((950, 950, 3), np.uint8))
                return path, 7, 3.0

        app = FastAPI()
        app.include_router(baipu.router, prefix="/baipu")
        app.state.capture = _FidCap(tmp_path)
        app.state.geometry = geo
        app.state.led = _FidLed()
        app.state.baipu_fiducial_mode = "every-move"
        app.state.baipu_collect = True
        c = TestClient(app)

        r = c.post("/baipu/capture", json={"game_id": "g", "move_index": -1, "sgf": "(;SZ[19];B[pd];W[dp])"})
        assert r.status_code == 200
        gc = r.json()["geometry_correction"]
        assert gc["status"] in ("corrected", "stale", "frozen", "off")
        assert "median_cells" in gc["drift"]


@pytest.mark.parametrize("sgf", ["(;SZ[19];B[aa];W[aa];W[aa])", "(;SZ[9]AW[ab][ba];B[aa])"])
def test_load_exposes_versioned_ff4_contract(client, sgf):
    response = client.post("/baipu/load", json={"sgf": sgf})
    assert response.status_code == 200
    data = response.json()
    assert data["replay_version"] == 2
    assert all("pre_removed" in s and "requires_placement" in s for s in data["steps"])


def test_load_rejects_out_of_board_before_negative_indexing(client):
    response = client.post("/baipu/load", json={"sgf": "(;SZ[9];B[as])"})
    assert response.status_code == 422
    assert "coordinate" in response.json()["detail"]
