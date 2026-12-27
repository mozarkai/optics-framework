import asyncio
import json
import logging
import signal
import subprocess
import sys
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from optics_framework.common import session_owners
from optics_framework.common.server_ops import (
    ENV_DRAIN_TIMEOUT_S,
    ENV_MAX_SESSIONS,
    DrainingServer,
    ServerState,
    drain_timeout_s,
    max_sessions,
)
from optics_framework.helper import serve


def _server(sessions: dict, timeout_s: float) -> tuple[DrainingServer, ServerState]:
    state = ServerState(lambda: len(sessions), lambda: 0)
    return DrainingServer(uvicorn.Config(FastAPI()), state, timeout_s), state


def _tick(server: DrainingServer) -> bool:
    return asyncio.run(server.on_tick(1))


def test_a_sigterm_drains_until_the_last_session_ends():
    sessions = {"a": object()}
    server, state = _server(sessions, timeout_s=60)

    server.handle_exit(signal.SIGTERM, None)

    assert (state.draining, state.readiness(), _tick(server)) == (True, "draining", False)
    sessions.clear()
    assert _tick(server) is True


def test_a_drain_that_ends_with_nothing_running_stops_at_once_without_an_error():
    """uvicorn reports a zero graceful timeout as exceeded ("Cancel 0 running task(s)") even with nothing to cancel."""
    errors = []
    handler = logging.Handler(logging.ERROR)
    handler.emit = errors.append
    uvicorn_log = logging.getLogger("uvicorn.error")
    uvicorn_log.addHandler(handler)
    server = DrainingServer(uvicorn.Config(FastAPI(), port=0, log_config=None), ServerState(lambda: 0, lambda: 0), 60)

    def sigterm_once_started():
        while not server.started:
            time.sleep(0.01)
        server.handle_exit(signal.SIGTERM, None)

    threading.Thread(target=sigterm_once_started, daemon=True).start()
    began = time.monotonic()
    try:
        server.run()
    finally:
        uvicorn_log.removeHandler(handler)
    assert ([record.getMessage() for record in errors], time.monotonic() - began < 3) == ([], True)


def test_a_drain_ends_cleanly_when_the_last_session_is_stopped_while_its_events_stream(monkeypatch):
    """The stop that ends the last session gets its answer, and its event stream ends, without an ERROR."""
    from optics_framework.common import expose_api
    from optics_framework.common.config_handler import Config
    from sse_starlette.sse import AppStatus

    class _ClosesOnceTheDrainEnds:
        def terminate(self):
            # the stop is still running when the drain ends, as with a device that takes a while to close
            while not server.should_exit:
                time.sleep(0.01)

    monkeypatch.setattr(expose_api.server_state, "draining", False)
    # sse_starlette ends every stream of the process once it sees a server exit; keep that out of later tests
    monkeypatch.setattr(AppStatus, "should_exit", False)
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    expose_api.session_manager.get_session(session_id).driver = _ClosesOnceTheDrainEnds()
    errors = []
    handler = logging.Handler(logging.ERROR)
    handler.emit = errors.append
    uvicorn_log = logging.getLogger("uvicorn.error")
    uvicorn_log.addHandler(handler)
    server = DrainingServer(
        uvicorn.Config(expose_api.app, port=0, log_config=None), expose_api.server_state, 60)
    seen = {}

    def client():
        while not server.started:
            time.sleep(0.01)
        base = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
        with httpx.Client(base_url=base, timeout=10) as http:
            with http.stream("GET", f"/v1/sessions/{session_id}/events") as stream:
                server.handle_exit(signal.SIGTERM, None)
                seen["stop"] = http.delete(f"/v1/sessions/{session_id}/stop").status_code
                seen["stream"] = sum(1 for _ in stream.iter_lines())

    reader = threading.Thread(target=client, daemon=True)
    reader.start()
    began = time.monotonic()
    try:
        server.run()
    finally:
        uvicorn_log.removeHandler(handler)
    reader.join(5)
    assert (seen.get("stop"), "stream" in seen, [r.getMessage() for r in errors]) == (200, True, [])
    assert time.monotonic() - began < 5


def test_a_drain_ends_at_its_timeout_with_sessions_still_open():
    server, _ = _server({"a": object()}, timeout_s=0.05)
    server.handle_exit(signal.SIGTERM, None)

    for _ in range(100):
        if _tick(server):
            break
        asyncio.run(asyncio.sleep(0.01))
    assert (server.should_exit, server.config.timeout_graceful_shutdown) == (True, 0)


def test_a_second_signal_during_a_drain_cancels_the_running_requests():
    server, _ = _server({"a": object()}, timeout_s=60)

    server.handle_exit(signal.SIGTERM, None)
    server.handle_exit(signal.SIGTERM, None)

    assert (server.should_exit, server.config.timeout_graceful_shutdown) == (True, 0)


@pytest.mark.parametrize("raw", ["nan", "inf", "-1", "soon"])
def test_a_drain_timeout_must_be_a_finite_number_of_zero_or_more(monkeypatch, raw):
    monkeypatch.setenv(ENV_DRAIN_TIMEOUT_S, raw)

    with pytest.raises(ValueError, match=ENV_DRAIN_TIMEOUT_S):
        drain_timeout_s()


def test_max_sessions_must_be_a_whole_number_of_zero_or_more(monkeypatch):
    monkeypatch.setenv(ENV_MAX_SESSIONS, "1.5")

    with pytest.raises(ValueError, match=ENV_MAX_SESSIONS):
        max_sessions()


@pytest.mark.parametrize(("signals", "sessions", "timeout_s"), [
    ([signal.SIGTERM], {}, 60),
    ([signal.SIGTERM], {"a": object()}, 0),
    ([signal.SIGINT], {"a": object()}, 60),
], ids=["no open session", "drain off", "Ctrl-C"])
def test_a_server_stops_at_once_when_there_is_nothing_to_drain_or_it_is_told_twice(signals, sessions, timeout_s):
    server, state = _server(sessions, timeout_s)

    for sig in signals:
        server.handle_exit(sig, None)

    assert state.draining is True
    assert _tick(server) is True
    assert server.should_exit is True


def test_sigterm_handler_does_not_read_sessions_or_log_until_the_event_loop_ticks():
    in_signal = True

    def in_use() -> int:
        if in_signal:
            raise AssertionError("in_use must not run inside the OS signal handler")
        return 1

    state = ServerState(in_use, lambda: 0)
    server = DrainingServer(uvicorn.Config(FastAPI()), state, timeout_s=60)

    server.handle_exit(signal.SIGTERM, None)
    assert (state.draining, server.should_exit) == (True, False)

    in_signal = False
    assert _tick(server) is False


def test_a_failed_lifespan_startup_exits_nonzero(monkeypatch):
    monkeypatch.setenv(session_owners.ENV_MAX_SESSIONS, "bad")
    with pytest.raises(SystemExit) as err:
        serve._serve_one_process({"host": "127.0.0.1", "port": 0, "log_level": "error", "access_log": False})
    assert err.value.code == 3


def test_serve_refuses_driver_capacity_limits_with_multiple_workers(monkeypatch):
    monkeypatch.setenv("OPTICS_MAX_SESSIONS_PER_DRIVER", "ble:1")
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *args, **kwargs: None)
    monkeypatch.setattr(serve._Workers, "run", lambda self: None)
    monkeypatch.setattr(uvicorn.Config, "bind_socket", lambda self: None)

    with pytest.raises(SystemExit, match="OPTICS_MAX_SESSIONS_PER_DRIVER.*--workers 1"):
        serve.run_uvicorn_server(port=0, workers=2)


def test_a_worker_of_a_multi_worker_serve_writes_each_uvicorn_line_once(monkeypatch):
    """A worker is a new process that applies only the log_config serve gives uvicorn, so that config alone must keep
    a uvicorn line from reaching the console again through the loggers above it."""
    given = {}
    monkeypatch.setattr(serve, "_apply_optics_logging_to_uvicorn", lambda: None)
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *_, **__: None)
    monkeypatch.setattr(serve, "_serve_workers", lambda options, workers: given.update(options))
    serve.run_uvicorn_server(workers=2)
    worker = (
        "import json, logging, sys, uvicorn\n"
        "uvicorn.Config('app:app', log_level='debug', log_config=json.loads(sys.argv[1]))\n"
        "logging.getLogger('uvicorn.error').info('Started server process [7]')\n"
        "logging.getLogger('uvicorn.access').info('GET /health 200')\n"
    )
    out = subprocess.run([sys.executable, "-c", worker, json.dumps(given["log_config"])],
                         capture_output=True, text=True, check=True).stdout
    assert (out.count("Started server process [7]"), out.count("GET /health 200")) == (1, 1)


@pytest.mark.parametrize(("platform", "workers", "warned"), [
    ("win32", 2, ["optics serve --workers 2 on Windows"]),
    ("linux", 2, []),
    ("win32", 1, []),
], ids=["workers on Windows", "workers elsewhere", "one process on Windows"])
def test_serve_warns_once_that_its_windows_workers_can_leave_a_request_waiting(monkeypatch, platform, workers, warned):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *args, **kwargs: None)
    monkeypatch.setattr(serve, "_serve_workers", lambda options, count: None)
    monkeypatch.setattr(serve, "_serve_one_process", lambda options: None)
    logged: list[str] = []
    monkeypatch.setattr(serve.internal_logger, "warning", lambda message, *args: logged.append(message % args))

    serve.run_uvicorn_server(port=0, workers=workers)

    assert [line.split(":")[0] for line in logged if "issues/2013" in line] == warned
