import asyncio
import contextlib
import signal
import sys
from types import SimpleNamespace
from typing import Any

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
from optics_framework.helper import serve, serve_worker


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


@pytest.mark.parametrize(("platform", "supported", "loop", "locked", "warned"), [
    ("win32", True, serve_worker.LOCKED_ACCEPT_LOOP, True, []),
    ("win32", False, "auto", False, ["optics serve --workers 2 on Windows"]),
    ("linux", True, "auto", False, []),
    ("darwin", True, "auto", False, []),
], ids=["Windows", "Windows, asyncio changed", "Linux", "macOS"])
def test_windows_workers_take_turns_to_accept_and_warn_when_they_cannot(monkeypatch, platform, supported, loop, locked,
                                                                        warned):
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(serve_worker, "locked_accept_supported", lambda: supported)
    monkeypatch.setattr(serve.server_metrics, "shared_by_workers", lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(serve.uvicorn.Config, "bind_socket", lambda self: None)
    started: list[tuple[uvicorn.Config, Any]] = []
    monkeypatch.setattr(serve, "_Workers", lambda config, target, sockets, metrics_dir: SimpleNamespace(
        run=lambda: started.append((config, target))))
    logged: list[str] = []
    monkeypatch.setattr(serve.internal_logger, "warning", lambda message, *args: logged.append(message % args))

    serve._serve_workers({"host": "127.0.0.1", "port": 0}, 2)

    [(config, target)] = started
    assert (config.loop, target.args[2] is not None) == (loop, locked)
    assert [line.split(":")[0] for line in logged if "issues/2013" in line] == warned
