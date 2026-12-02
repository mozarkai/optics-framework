"""Whether OPTICS_START_CLEANUP_TIMEOUT_S bounds the server process, or only the lifespan wait."""
from __future__ import annotations

import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

_PROBE = Path(__file__).with_name("serve_shutdown_probe.py")
_CLEANUP_TIMEOUT_S = 0.5
_DEADLINE_S = 60.0


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _reader(stream, lines: queue.Queue) -> None:
    for line in stream:
        lines.put(line)
    lines.put(None)


def _wait(proc: subprocess.Popen, lines: queue.Queue, marks: dict, until: str) -> list[str]:
    """Read the child until ``until`` is marked. A deadline fails the test if the event never arrives."""
    seen: list[str] = []
    deadline = time.perf_counter() + _DEADLINE_S
    while until not in marks:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            pytest.fail(f"no {until} within {_DEADLINE_S}s; process={proc.poll()}; saw {seen}")
        try:
            line = lines.get(timeout=remaining)
        except queue.Empty:
            pytest.fail(f"no {until} within {_DEADLINE_S}s; process={proc.poll()}; saw {seen}")
        if line is None:
            pytest.fail(f"probe exited {proc.poll()} before {until}; saw {seen}")
        text = line.rstrip()
        seen.append(text)
        if text.startswith("MARK "):
            parts = text.split()
            marks[parts[1]] = float(parts[2])
            if len(parts) > 3:
                marks[f"{parts[1]}_EXTRA"] = " ".join(parts[3:])
    return seen


def _send(proc: subprocess.Popen, command: str) -> None:
    assert proc.stdin is not None
    proc.stdin.write(command + "\n")
    proc.stdin.flush()


def _post_start(port: int) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port))
    body = b"{}"
    request = (
        f"POST /v1/sessions/start HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer probe-token\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n"
        f"\r\n"
    ).encode() + body
    sock.sendall(request)
    return sock


def _state(seen: list[str]) -> dict:
    line = next(item for item in seen if item.startswith("STATE "))
    return json.loads(line.split(" ", 1)[1])


def test_cleanup_timeout_does_not_bound_process_exit():
    port = _free_port()
    env = {key: value for key, value in os.environ.items() if not key.startswith("OPTICS_")}
    env["OPTICS_START_CLEANUP_TIMEOUT_S"] = str(_CLEANUP_TIMEOUT_S)
    env["OPTICS_API_TOKEN"] = "probe-token"
    env["OPTICS_MAX_SESSIONS_PER_CALLER"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, str(_PROBE), str(port)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        text=True,
        bufsize=1,
    )
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_reader, args=(proc.stdout, lines), daemon=True).start()
    marks: dict = {}
    try:
        _wait(proc, lines, marks, "READY")
        client = _post_start(port)
        _wait(proc, lines, marks, "BLOCKED")
        client.close()
        _send(proc, "cancel")
        _wait(proc, lines, marks, "CLEANUP_SCHEDULED")
        _send(proc, "shutdown")
        _wait(proc, lines, marks, "EXECUTOR_START")

        lifespan_s = marks["LIFESPAN_CLEANUP_END"] - marks["LIFESPAN_CLEANUP_START"]
        uvicorn_s = marks["UVICORN_SHUTDOWN_END"] - marks["UVICORN_SHUTDOWN_START"]
        assert proc.poll() is None
        assert "RELEASED" not in marks
        assert "LOOP_CLOSE_END" not in marks
        assert "EXECUTOR_END" not in marks
        assert lifespan_s >= _CLEANUP_TIMEOUT_S * 0.8
        assert marks["LIFESPAN_CLEANUP_END"] < marks["EXECUTOR_START"]
        assert marks["UVICORN_SHUTDOWN_END"] < marks["LOOP_CLOSE_START"] < marks["EXECUTOR_START"]
        assert "timeout=300" in marks["EXECUTOR_START_EXTRA"]
        assert marks["BLOCKED_EXTRA"] == "daemon=0"

        _send(proc, "release")
        seen = _wait(proc, lines, marks, "PROCESS_RETURNED")
        code = proc.wait(timeout=_DEADLINE_S)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    state = _state(seen)
    for path in state["dirs"]:
        shutil.rmtree(path, ignore_errors=True)
    executor_s = marks["EXECUTOR_END"] - marks["EXECUTOR_START"]
    loop_s = marks["LOOP_CLOSE_END"] - marks["LOOP_CLOSE_START"]
    assert code == 0
    assert marks["CLEANUP_DONE"] > marks["RELEASED"]
    assert marks["RELEASED"] > marks["EXECUTOR_START"]
    assert marks["EXECUTOR_END"] > marks["RELEASED"]
    print(
        json.dumps(
            {
                "lifespan_s": round(lifespan_s, 3),
                "uvicorn_s": round(uvicorn_s, 3),
                "loop_s": round(loop_s, 3),
                "executor_s": round(executor_s, 3),
                "state": state,
                "marks": {name: round(stamp, 3) for name, stamp in marks.items() if isinstance(stamp, float)},
            }
        )
    )
    assert state["pending"] == 0
    assert state["sessions"] == 0
    assert state["active"] == 0
    assert state["dirs"] == []
