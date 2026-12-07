"""``optics serve --workers 2`` in its own process: a SIGTERM drains every worker, and /metrics adds them up."""
import contextlib
import http.client
import importlib.util
import json
import os
import pathlib
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional

import pytest

from tests.units.common.test_server_metrics import _sample

pytestmark = pytest.mark.black_box

ROOT = pathlib.Path(__file__).resolve().parents[2]
WAIT_S = 120  # two workers import the whole framework at start, which takes a while on a slow CI machine
needs_extra = pytest.mark.skipif(importlib.util.find_spec("prometheus_client") is None,
                                 reason="needs the metrics extra")
posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Windows has no SIGTERM to send: uvicorn stops a worker there with a console Ctrl-Break, which reaches "
           "every process of the console, so the workers stop at once and no drain starts",
)
SESSIONS = "optics_sessions_open"


class _Backend(ThreadingHTTPServer):
    """An Appium server that opens every session, and an API whose ``/slow`` answers once the test releases it."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Answer)
        self.called = threading.Event()
        self.release = threading.Event()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


class _Answer(BaseHTTPRequestHandler):
    server: _Backend

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self.path == "/slow":
            self.server.called.set()
            self.server.release.wait(WAIT_S)
            body: Any = {"slow": "done"}
        elif (self.command, self.path) == ("POST", "/session"):
            body = {"value": {"sessionId": "appium-1", "capabilities": {"platformName": "Android"}}}
        else:
            body = {"value": None}
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = do_DELETE = _answer

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture
def backend():
    server = _Backend()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _until(check: Callable[[], Any], wait_s: float = WAIT_S) -> Any:
    deadline = time.monotonic() + wait_s
    while not (result := check()) and time.monotonic() < deadline:
        time.sleep(0.1)
    return result


def _call(conn: http.client.HTTPConnection, method: str, path: str, body: Optional[dict] = None) -> tuple[int, Any]:
    conn.request(method, path, body=json.dumps(body) if body is not None else None,
                 headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    data = resp.read()
    return resp.status, json.loads(data) if resp.headers.get_content_type() == "application/json" else data.decode()


def _get(port: int, path: str) -> tuple[Optional[int], Any]:
    """One request on a new connection, which any worker may take; ``None`` while no worker answers."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        return _call(conn, "GET", path)
    except OSError:
        return None, None
    finally:
        conn.close()


def _start_body(backend: _Backend) -> dict:
    api = {"name": "Slow", "endpoint": "/slow", "request": {"method": "GET", "timeout": WAIT_S}}
    return {
        "driver_sources": [{"appium": {"url": backend.url, "capabilities": {"platformName": "Android"}}}],
        "api_data": {"api": {"collections": {"backend": {"name": "Backend", "base_url": backend.url,
                                                          "apis": {"slow": api}}}}},
    }


def _open_session(port: int, backend: _Backend) -> tuple[http.client.HTTPConnection, str]:
    """A session, and the kept-alive connection to the worker that holds it; a start that a full worker refuses is
    sent again on a new connection, which the other worker may take."""
    deadline = time.monotonic() + WAIT_S
    while True:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=WAIT_S)
        status, body = _call(conn, "POST", "/v1/sessions/start", _start_body(backend))
        if status == 200:
            return conn, body["session_id"]
        conn.close()
        assert status == 503, body
        assert time.monotonic() < deadline, "no worker took the session"


def _worker_pids(tmp_path) -> set[int]:
    """The workers that wrote metrics: each keeps its open sessions in a file named after its pid."""
    return {int(re.search(r"_(\d+)\.db$", path.name)[1]) for path in tmp_path.rglob("gauge_livesum_*.db")}


@contextlib.contextmanager
def _serving(tmp_path, backend: _Backend, **env: str):
    """``optics serve --workers 2`` on a free port, its metrics under ``tmp_path``; killed with its workers at the end."""
    port = _free_port()
    # run in tmp_path, which keeps its outputs, with this checkout's code first
    path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")]))
    environ = {**os.environ, "PYTHONPATH": path, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path),
               "OPTICS_API_ALLOWED_HOSTS": f"127.0.0.1:{backend.server_port}", **env}
    log_path = tmp_path / "serve.log"
    # Windows: a console of its own, since uvicorn's Ctrl-Break to a worker reaches every process of the console
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    with log_path.open("wb") as log:
        server = subprocess.Popen(
            [sys.executable, "-m", "optics_framework.helper.cli", "serve", "--port", str(port), "--workers", "2"],
            cwd=tmp_path, env=environ, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, creationflags=flags,
            start_new_session=sys.platform != "win32",  # a SIGTERM to it reaches the parent alone, as docker stop's does
        )
    try:
        _until(lambda: _get(port, "/livez")[0] == 200 or server.poll() is not None)
        assert server.poll() is None, log_path.read_text(errors="replace")[-4000:]
        assert _get(port, "/livez")[0] == 200, log_path.read_text(errors="replace")[-4000:]
        yield server, port
    finally:
        if server.poll() is None:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(server.pid)], capture_output=True, check=False)
            else:
                os.killpg(server.pid, signal.SIGKILL)
        server.wait(WAIT_S)


def _metric(port: int, name: str, **labels: str) -> Optional[float]:
    """One sample of a scrape that any worker may answer."""
    status, text = _get(port, "/metrics")
    return _sample(text, name, **labels) if status == 200 else None


def _starts(port: int) -> Optional[float]:
    return _metric(port, "optics_http_request_duration_seconds_count", method="POST", route="/v1/sessions/start",
                   status="200")


@needs_extra
def test_metrics_add_up_every_worker_and_forget_the_sessions_of_one_that_exits(tmp_path, backend):
    # a worker holds one session at most, so the second start that opens lands on the other worker
    with _serving(tmp_path, backend, OPTICS_MAX_SESSIONS="1") as (_, port):
        first, first_id = _open_session(port, backend)
        _open_session(port, backend)

        assert (_metric(port, SESSIONS), _starts(port)) == (2, 2)
        assert _call(first, "DELETE", f"/v1/sessions/{first_id}/stop")[0] == 200
        assert _metric(port, SESSIONS) == 1
        _open_session(port, backend)  # the worker that ended its session takes the next one
        assert _metric(port, SESSIONS) == 2

        # uvicorn replaces a worker that died: its session is gone, its requests still count
        pids = _worker_pids(tmp_path)
        assert len(pids) == 2
        # on Windows os.kill ends the process whatever the signal, as SIGKILL does
        os.kill(pids.pop(), signal.SIGTERM if sys.platform == "win32" else signal.SIGKILL)

        assert _until(lambda: _metric(port, SESSIONS) == 1)
        assert _starts(port) == 3


@posix_only
def test_a_sigterm_lets_a_running_keyword_finish_and_its_session_end_before_the_workers_exit(tmp_path, backend):
    with _serving(tmp_path, backend, OPTICS_DRAIN_TIMEOUT_S="60") as (server, port):
        conn, session_id = _open_session(port, backend)
        with ThreadPoolExecutor(max_workers=1) as pool:
            action = pool.submit(_call, conn, "POST", f"/v1/sessions/{session_id}/action",
                                 {"mode": "keyword", "keyword": "Invoke API", "params": ["backend.slow"]})
            assert backend.called.wait(WAIT_S)

            server.send_signal(signal.SIGTERM)

            # the workers drain instead of stopping: they still answer, and send new sessions elsewhere
            assert _until(lambda: _get(port, "/readyz")[1] == {"status": "draining"})
            assert server.poll() is None
            backend.release.set()
            status, body = action.result(WAIT_S)
        assert (status, body["status"]) == (200, "SUCCESS")
        assert _call(conn, "DELETE", f"/v1/sessions/{session_id}/stop")[0] == 200
        assert server.wait(WAIT_S) == 0


@posix_only
def test_a_second_sigterm_stops_the_draining_workers_at_once(tmp_path, backend):
    with _serving(tmp_path, backend, OPTICS_DRAIN_TIMEOUT_S="600") as (server, port):
        _open_session(port, backend)
        server.send_signal(signal.SIGTERM)
        assert _until(lambda: _get(port, "/readyz")[1] == {"status": "draining"})

        server.send_signal(signal.SIGTERM)

        assert server.wait(WAIT_S) == 0
