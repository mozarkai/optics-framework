"""``optics serve --workers 2`` keeps answering each worker's kept-alive connection while other clients connect (#2013)."""
import contextlib
import http.client
import os
import pathlib
import re
import signal
import socket
import subprocess
import sys
import time
from typing import Iterator, Optional

import pytest

pytestmark = pytest.mark.black_box

ROOT = pathlib.Path(__file__).resolve().parents[2]
WAIT_S = 120  # two workers import the whole framework at start, which takes a while on a slow CI machine
REPLY_S = 3
ROUNDS = 40


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _health(conn: http.client.HTTPConnection) -> int:
    conn.request("GET", "/health")
    resp = conn.getresponse()
    resp.read()
    return resp.status


def _answers(port: int) -> bool:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        return _health(conn) == 200
    except OSError:
        return False
    finally:
        conn.close()


@contextlib.contextmanager
def _serving(tmp_path: pathlib.Path) -> Iterator[tuple[int, pathlib.Path]]:
    """``optics serve --workers 2`` on a free port, its console in ``serve.log``; killed with its workers at the end."""
    port = _free_port()
    path = os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")]))
    log_path = tmp_path / "serve.log"
    own_group = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if sys.platform == "win32"
                 else {"start_new_session": True})
    with log_path.open("wb") as log:
        server = subprocess.Popen(
            [sys.executable, "-m", "optics_framework.helper.cli", "serve", "--port", str(port), "--workers", "2"],
            cwd=tmp_path, env={**os.environ, "PYTHONPATH": path}, stdin=subprocess.DEVNULL, stdout=log,
            stderr=subprocess.STDOUT, **own_group,
        )
    try:
        deadline = time.monotonic() + WAIT_S
        while not _answers(port) and server.poll() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        assert _answers(port), log_path.read_text(errors="replace")[-4000:]
        yield port, log_path
    finally:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(server.pid)], capture_output=True)
        elif server.poll() is None:
            os.killpg(server.pid, signal.SIGKILL)
        server.wait(WAIT_S)


def _worker_of(log_path: pathlib.Path, client_port: int) -> Optional[int]:
    """The pid of the worker whose access log line names this client port."""
    pattern = re.compile(rf"pid=(\d+) .*127\.0\.0\.1:{client_port} - \"GET /health")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if match := pattern.search(log_path.read_text(errors="replace")):
            return int(match[1])
        time.sleep(0.05)
    return None


def _until_both_workers_answer(port: int, log_path: pathlib.Path) -> None:
    """Wait until two workers have answered, so no connection the test holds waits for the second one to start: uvicorn
    closes a kept-alive connection that has been idle for 5 s."""
    seen: set[int] = set()
    deadline = time.monotonic() + WAIT_S
    while len(seen) < 2:
        assert time.monotonic() < deadline, f"no request reached a second worker: {sorted(seen)}"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=REPLY_S)
        try:
            assert _health(conn) == 200
            pid = _worker_of(log_path, conn.sock.getsockname()[1])
        finally:
            conn.close()
        assert pid is not None, log_path.read_text(errors="replace")[-4000:]
        seen.add(pid)


def _a_connection_to_each_worker(port: int, log_path: pathlib.Path) -> dict[int, http.client.HTTPConnection]:
    """Kept-alive connections, one held by each of the two workers, found by the pid in the access log."""
    _until_both_workers_answer(port, log_path)
    held: dict[int, http.client.HTTPConnection] = {}
    deadline = time.monotonic() + WAIT_S
    while len(held) < 2:
        assert time.monotonic() < deadline, f"no connection reached a second worker: {sorted(held)}"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=REPLY_S)
        assert _health(conn) == 200
        pid = _worker_of(log_path, conn.sock.getsockname()[1])
        assert pid is not None, log_path.read_text(errors="replace")[-4000:]
        if pid in held:
            conn.close()
        else:
            held[pid] = conn
    return held


def test_each_worker_answers_its_kept_alive_connection_after_another_client_connects(tmp_path):
    # A new connection wakes every worker on the shared socket. On Windows, the one that lost the race used to wait in
    # accept() until the next connection came, and its kept-alive connections got no reply meanwhile.
    with _serving(tmp_path) as (port, log_path):
        held = _a_connection_to_each_worker(port, log_path)
        try:
            for round_ in range(1, ROUNDS + 1):
                socket.create_connection(("127.0.0.1", port), REPLY_S).close()
                time.sleep(0.2)
                for pid, conn in held.items():
                    local = conn.sock.getsockname()
                    try:
                        status = _health(conn)
                    except TimeoutError:
                        pytest.fail(f"round {round_}: worker {pid} gave its kept-alive connection no reply within "
                                    f"{REPLY_S} s after another client connected")
                    assert (status, conn.sock.getsockname()) == (200, local)
        finally:
            for conn in held.values():
                conn.close()
