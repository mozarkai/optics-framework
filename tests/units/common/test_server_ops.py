import asyncio
import json
import signal
import subprocess
import sys

import pytest
import uvicorn
from fastapi import FastAPI

from optics_framework.common import expose_api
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
    # an event stream of an ended session would otherwise hold the shutdown open
    assert server.config.timeout_graceful_shutdown == 0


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


@pytest.mark.parametrize("raw", ["-1", "1.5", "soon"])
def test_max_sessions_must_be_a_whole_number_of_zero_or_more(monkeypatch, raw):
    monkeypatch.setenv(ENV_MAX_SESSIONS, raw)

    with pytest.raises(ValueError, match=ENV_MAX_SESSIONS):
        max_sessions()


@pytest.mark.parametrize(("signals", "sessions", "timeout_s"), [
    ([signal.SIGTERM], {}, 60),
    ([signal.SIGTERM], {"a": object()}, 0),
    ([signal.SIGTERM, signal.SIGTERM], {"a": object()}, 60),
    ([signal.SIGINT], {"a": object()}, 60),
], ids=["no open session", "drain off", "second SIGTERM", "Ctrl-C"])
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
    monkeypatch.setenv(expose_api.ENV_MAX_SESSIONS, "bad")
    with pytest.raises(SystemExit) as err:
        serve._serve_one_process({"host": "127.0.0.1", "port": 0, "log_level": "error", "access_log": False})
    assert err.value.code == 3


def test_a_worker_of_a_multi_worker_serve_writes_each_uvicorn_line_once(monkeypatch):
    """A worker is a new process that applies only the log_config serve gives uvicorn, so that config alone must keep
    a uvicorn line from reaching the console again through the loggers above it."""
    given = {}
    monkeypatch.setattr(serve, "_apply_optics_logging_to_uvicorn", lambda: None)
    monkeypatch.setattr(serve.updates, "refresh_in_background", lambda *_, **__: None)
    monkeypatch.setattr(serve.uvicorn, "run", lambda app, **options: given.update(options))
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
