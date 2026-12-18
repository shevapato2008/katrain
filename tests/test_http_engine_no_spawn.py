import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest

import katrain.core.engine as engine_module
from katrain.core.base_katrain import KaTrainBase
from katrain.core.engine import KataGoHttpEngine


class _Handler(BaseHTTPRequestHandler):
    # HTTP/1.1 so the server keeps the connection alive — required to actually
    # exercise the keep-alive Session (HTTP/1.0, the BaseHTTPRequestHandler
    # default, would close after every response and never validate reuse).
    protocol_version = "HTTP/1.1"
    # Class-level knobs the fixture resets before each test.
    status = 200
    delay = 0.0
    big = False

    def _payload(self):
        move_infos = [{"move": "D4", "visits": 10}]
        if _Handler.big:
            move_infos = move_infos * 1000  # large-response coverage (migrated)
        return {
            "id": "x",
            "moveInfos": move_infos,
            "rootInfo": {"visits": 10, "winrate": 0.5},
            "isDuringSearch": False,
        }

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        self.rfile.read(length)
        if _Handler.delay:
            time.sleep(_Handler.delay)
        body = json.dumps(self._payload()).encode("utf-8")
        try:
            self.send_response(_Handler.status)
            self.send_header("Content-type", "application/json")
            self.send_header("Content-Length", str(len(body)))  # required for HTTP/1.1 keep-alive
            self.end_headers()
            self.wfile.write(body)
        except BrokenPipeError:
            pass  # client timed out and went away — not a server-side failure

    def log_message(self, *args):
        pass  # silence server logs


class _ConcurrentHTTPServer(ThreadingHTTPServer):
    # The concurrency test opens eight connections at once; the stdlib backlog is only five.
    # Leave headroom so a busy full suite measures session reuse, not listen-queue overflow.
    request_queue_size = 16


@pytest.fixture
def server():
    _Handler.status = 200
    _Handler.delay = 0.0
    _Handler.big = False
    httpd = _ConcurrentHTTPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield port
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=2.0)


def _make_engine(port, timeout=8.0):
    katrain = KaTrainBase(force_package_config=True, debug_level=0)
    config = dict(katrain.config("engine"))
    config["backend"] = "http"
    config["http_url"] = f"http://127.0.0.1:{port}"
    config["http_timeout"] = timeout
    return KataGoHttpEngine(katrain, config)


def test_post_json_returns_parsed_json(server):
    engine = _make_engine(server)
    try:
        result = engine._post_json({"id": "q1", "moves": []})
        assert "moveInfos" in result
        assert result["rootInfo"]["visits"] == 10
    finally:
        engine.shutdown(finish=False)


def test_post_json_creates_no_subprocess(server):
    engine = _make_engine(server)
    try:
        with mock.patch("subprocess.Popen") as popen, mock.patch("multiprocessing.get_context") as get_context:
            result = engine._post_json({"id": "q2", "moves": []})
        assert "moveInfos" in result
        get_context.assert_not_called()
        popen.assert_not_called()
    finally:
        engine.shutdown(finish=False)


def test_engine_module_drops_spawn_symbols():
    # Static guard: the de-spawn refactor must not reintroduce the worker import
    # or the multiprocessing module reference at the engine module level.
    assert not hasattr(engine_module, "do_request")
    assert not hasattr(engine_module, "multiprocessing")


def test_post_json_raises_on_http_error(server):
    _Handler.status = 500
    engine = _make_engine(server)
    try:
        with pytest.raises(Exception) as excinfo:
            engine._post_json({"id": "q3", "moves": []})
        assert "500" in str(excinfo.value)
    finally:
        engine.shutdown(finish=False)


def test_post_json_raises_on_timeout(server):
    _Handler.delay = 1.0
    engine = _make_engine(server, timeout=0.2)
    try:
        with pytest.raises(Exception):
            engine._post_json({"id": "q4", "moves": []})
    finally:
        engine.shutdown(finish=False)


def test_post_json_large_response_not_truncated(server):
    _Handler.big = True
    engine = _make_engine(server)
    try:
        result = engine._post_json({"id": "q5", "moves": []})
        assert len(result["moveInfos"]) == 1000
    finally:
        engine.shutdown(finish=False)


def test_concurrent_post_json_share_one_session(server):
    engine = _make_engine(server)
    results = {}
    errors = {}

    def worker(i):
        try:
            results[i] = engine._post_json({"id": f"c{i}", "moves": []})
        except Exception as e:  # pragma: no cover - failure path
            errors[i] = e

    try:
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)
        assert not errors
        assert len(results) == 8
        assert all("moveInfos" in r for r in results.values())
    finally:
        engine.shutdown(finish=False)


def test_handle_request_routes_http_error_to_callback(server):
    _Handler.status = 500
    engine = _make_engine(server)
    captured = {}
    done = threading.Event()

    def error_callback(payload):
        captured.update(payload)
        done.set()

    try:
        engine.send_query({"moves": []}, callback=None, error_callback=error_callback)
        assert done.wait(timeout=10.0)
        assert "error" in captured
        assert "id" in captured
        assert engine.available is False
    finally:
        engine.shutdown(finish=False)


def test_restart_during_inflight_does_not_corrupt_availability(server):
    # A slow, erroring request started before restart() must not flip _available
    # on the freshly restarted (new-generation) engine when its torn-down session
    # surfaces the 500 after restart(). The generation guard must block that write.
    _Handler.delay = 0.8
    _Handler.status = 500
    engine = _make_engine(server, timeout=8.0)
    try:
        engine.send_query({"moves": []}, callback=None, error_callback=lambda p: None)
        time.sleep(0.2)  # request is now inside the server's delay window, pre-response
        engine.restart()  # bumps generation, builds a fresh session, closes the old one
        time.sleep(1.2)  # stale request returns 500 and runs _handle_request.except
        assert engine.available is True  # generation guard blocked the stale write
    finally:
        engine.shutdown(finish=False)


def _recv_http_request(conn):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            return buf
        buf += chunk
    header_bytes, body = buf.split(b"\r\n\r\n", 1)
    content_length = 0
    for line in header_bytes.split(b"\r\n")[1:]:
        if line.lower().startswith(b"content-length:"):
            content_length = int(line.split(b":", 1)[1].strip())
            break
    while len(body) < content_length:
        chunk = conn.recv(4096)
        if not chunk:
            break
        body += chunk
    return header_bytes + b"\r\n\r\n" + body


def test_post_json_retries_once_on_stale_keepalive_disconnect():
    import socket

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.settimeout(5.0)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    seen_connections = 0
    post_count = 0
    retry_request_bytes = b""

    def serve():
        nonlocal seen_connections, post_count, retry_request_bytes
        conn1, _ = srv.accept()
        conn1.settimeout(5.0)
        seen_connections += 1
        _recv_http_request(conn1)
        post_count += 1
        body1 = json.dumps({"id": "q1", "moveInfos": [{"move": "D4", "visits": 1}], "rootInfo": {"visits": 1}}).encode()
        conn1.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body1)).encode()
            + b"\r\n\r\n"
            + body1
        )
        # Wait for the 2nd pooled request bytes on conn1, then drop before responding -> RemoteDisconnected
        _recv_http_request(conn1)
        post_count += 1
        conn1.close()

        conn2, _ = srv.accept()
        conn2.settimeout(5.0)
        seen_connections += 1
        retry_request_bytes = _recv_http_request(conn2)
        post_count += 1
        body2 = json.dumps({"id": "q2", "moveInfos": [{"move": "Q16", "visits": 1}], "rootInfo": {"visits": 1}}).encode()
        conn2.sendall(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body2)).encode()
            + b"\r\n\r\n"
            + body2
        )
        conn2.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    engine = _make_engine(port, timeout=2.0)
    engine._session.trust_env = False
    try:
        r1 = engine._post_json({"id": "q1", "moves": []})
        assert r1["id"] == "q1"
        r2 = engine._post_json({"id": "q2", "moves": []})
        assert r2["id"] == "q2"
        assert r2["moveInfos"][0]["move"] == "Q16"
        assert seen_connections == 2
        assert post_count == 3
        assert engine.available is True
        assert b"connection: close" in retry_request_bytes.lower()
    finally:
        engine.shutdown(finish=False)
        srv.close()
        t.join(timeout=2.0)


def test_post_json_does_not_retry_http_500_or_timeout(server):
    calls = 0
    engine = _make_engine(server, timeout=0.2)
    engine._session.trust_env = False
    orig_post = engine._session.post

    def counted_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_post(*args, **kwargs)

    engine._session.post = counted_post
    try:
        _Handler.status = 500
        with pytest.raises(RuntimeError, match="HTTP 500"):
            engine._post_json({"id": "e500", "moves": []})
        assert calls == 1

        calls = 0
        _Handler.status = 200
        _Handler.delay = 0.8
        with pytest.raises(Exception):
            engine._post_json({"id": "etimeout", "moves": []})
        assert calls == 1
    finally:
        engine.shutdown(finish=False)


def test_post_json_does_not_retry_connection_refused():
    import socket
    import requests

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    unused_port = s.getsockname()[1]
    s.close()

    calls = 0
    engine = _make_engine(unused_port, timeout=1.0)
    engine._session.trust_env = False
    orig_post = engine._session.post

    def counted_post(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig_post(*args, **kwargs)

    engine._session.post = counted_post
    try:
        with pytest.raises(requests.exceptions.ConnectionError):
            engine._post_json({"id": "erefused", "moves": []})
        assert calls == 1
    finally:
        engine.shutdown(finish=False)


def test_human_style_strategy_retries_once_on_transient_query_error():
    from types import SimpleNamespace
    from katrain.core.ai import HumanStyleStrategy
    from katrain.core.constants import OUTPUT_INFO

    calls = 0
    logs = []

    class FakeEngine:
        has_human_model = True

        def check_alive(self, exception_if_dead=False):
            return True

        def request_analysis(self, cn, callback, error_callback=None, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                error_callback({"error": "HTTP analysis request failed: RemoteDisconnected"})
            else:
                callback({"humanPolicy": [0.9] + [0.0] * 361, "moveInfos": [{"move": "A19"}]}, False)

    node = SimpleNamespace(player="W", next_player="W")
    game = SimpleNamespace(
        board_size=(19, 19),
        current_node=node,
        engines={"W": FakeEngine()},
        katrain=SimpleNamespace(log=lambda msg, level=None: logs.append((msg, level))),
        manual_score=None,
    )
    strat = HumanStyleStrategy(game, {"human_kyu_rank": 1, "modern_style": False})
    move, thoughts = strat.generate_move()
    assert calls == 2
    assert move.coords is not None
    assert "A19" in move.gtp() or thoughts
    assert ("[HumanStyleStrategy] Retrying failed/empty human analysis query once", OUTPUT_INFO) in logs
