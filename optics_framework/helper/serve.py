import functools
import logging
import os
import signal
import socket
import sys
from typing import Callable, Optional

import uvicorn
from uvicorn.supervisors import Multiprocess

from optics_framework.common import server_metrics
from optics_framework.common.http_guard import check_http_guards, warn_if_exposed
from optics_framework.common.logging_config import internal_logger
from optics_framework.helper import serve_worker, updates

# Local console format for optics serve only (keeps global logging_config unchanged)
CONSOLE_FORMAT = "%(levelname)s | %(asctime)s | pid=%(process)d | %(name)s:%(funcName)s:%(lineno)d | %(message)s"

APP_STRING = "optics_framework.common.expose_api:app"

# uvicorn's Windows workers share one socket, and one of them can wait in accept() until another client connects.
WINDOWS_WORKERS_WARNING = (
    "optics serve --workers %d on Windows: a worker can wait until another client connects, and a request on a "
    "session's kept-alive connection to it gets no reply meanwhile. On Windows, run one worker per port behind a "
    "proxy instead: https://github.com/mozarkai/optics-framework/issues/2013"
)


def _apply_optics_logging_to_uvicorn() -> None:
    """Copy Optics console handlers to uvicorn and root loggers."""
    try:
        handlers = (
            internal_logger.handlers[:]
            if internal_logger and internal_logger.handlers
            else []
        )
        if not handlers:
            return

        server_loggers = (
            "uvicorn.access",
            "uvicorn.error",
            "uvicorn",
        )
        for name in server_loggers:
            lg = logging.getLogger(name)
            lg.handlers = list(handlers)
            try:
                lg.setLevel(handlers[0].level)
            except (AttributeError, IndexError, ValueError, TypeError) as e:
                internal_logger.debug("Failed to set logger level for %s: %s", name, e)
                lg.setLevel(logging.DEBUG)
            lg.propagate = False

        root = logging.getLogger()
        root.handlers = list(handlers)
        root.setLevel(logging.DEBUG)
    except (AttributeError, RuntimeError, OSError, TypeError, ValueError) as e:
        try:
            internal_logger.debug("Error applying optics logging to uvicorn: %s", e)
        except Exception:
            print("Error applying optics logging to uvicorn, and internal_logger is unavailable.")


def run_uvicorn_server(host: str = "127.0.0.1", port: int = 8000, workers: int = 1,
                       keep_alive_s: Optional[float] = None):
    # Before uvicorn: one that cannot build the guards still listens, answering every request with 500.
    check_http_guards()
    _apply_optics_logging_to_uvicorn()
    warn_if_exposed("optics serve", host)
    updates.refresh_in_background("serve", then=internal_logger.warning)

    log_config = {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {
            "optics": {
                "format": CONSOLE_FORMAT,
                "datefmt": "%H:%M:%S",
            }
        },
        "handlers": {
            "console": {
                "class": "logging.StreamHandler",
                "formatter": "optics",
                "stream": "ext://sys.stdout",
            }
        },
        # Each uvicorn logger writes its own lines: a worker never runs _apply_optics_logging_to_uvicorn, so without
        # propagate False a line would also reach the console through "uvicorn" and root, three times in all.
        "loggers": {
            "uvicorn": {"handlers": ["console"], "level": "DEBUG", "propagate": False},
            "uvicorn.error": {"handlers": ["console"], "level": "ERROR", "propagate": False},
            "uvicorn.access": {"handlers": ["console"], "level": "INFO", "propagate": False},
        },
        "root": {"handlers": ["console"], "level": "DEBUG"},
    }

    options = {"host": host, "port": port, "log_level": "debug", "access_log": True, "log_config": log_config,
               "timeout_keep_alive": keep_alive_s if keep_alive_s is not None else _read_keep_alive()}
    if workers > 1:
        if sys.platform == "win32":
            internal_logger.warning(WINDOWS_WORKERS_WARNING, workers)
        _serve_workers(options, workers)
        return
    _serve_one_process(options)


def _read_server_ops() -> tuple[int, float]:
    from optics_framework.common.server_ops import drain_timeout_s, max_sessions

    try:
        return max_sessions(), drain_timeout_s()
    except ValueError as e:
        raise SystemExit(f"optics serve: {e}") from e


def _read_keep_alive() -> float:
    from optics_framework.common.server_ops import keep_alive_s

    try:
        return keep_alive_s()
    except ValueError as e:
        raise SystemExit(f"optics serve: {e}") from e


def _serve_one_process(options: dict) -> None:
    """Serve in this process, which holds the sessions, so the session limit and a SIGTERM drain apply."""
    from optics_framework.common import expose_api
    from optics_framework.common.server_ops import DrainingServer

    limit, timeout_s = _read_server_ops()
    expose_api.session_manager.limit = limit
    server = DrainingServer(uvicorn.Config(expose_api.app, **options), expose_api.server_state, timeout_s)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    if not server.started:
        # Match uvicorn.run's STARTUP_FAILURE (3) when lifespan or socket bind fails.
        raise SystemExit(3)


def _serve_workers(options: dict, workers: int) -> None:
    """Serve from ``workers`` processes on one socket, each with its own sessions, its own drain and shared metrics."""
    from optics_framework.common.server_ops import ENV_MAX_SESSIONS_PER_DRIVER, max_sessions_per_driver

    _, timeout_s = _read_server_ops()  # a bad value stops the server before any worker starts
    try:
        driver_limits = max_sessions_per_driver()
    except ValueError as e:
        raise SystemExit(f"optics serve: {e}") from e
    if driver_limits:
        raise SystemExit(f"optics serve: {ENV_MAX_SESSIONS_PER_DRIVER} requires --workers 1")

    config = uvicorn.Config(APP_STRING, workers=workers, **options)
    with server_metrics.shared_by_workers() as metrics_dir:
        target = functools.partial(serve_worker.serve, config, timeout_s)
        try:
            _Workers(config, target, [config.bind_socket()], metrics_dir).run()
        except KeyboardInterrupt:
            pass


class _Workers(Multiprocess):
    """uvicorn's supervisor, which passes every stop on to its workers as one process takes it, and forgets the
    sessions of a worker that exits."""

    def __init__(self, config: uvicorn.Config, target: Callable[[Optional[list[socket.socket]]], None],
                 sockets: list[socket.socket], metrics_dir: Optional[str]) -> None:
        super().__init__(config, target, sockets)
        self._metrics_dir = metrics_dir
        self._pids: set[int] = set()
        self._exited: set[int] = set()
        self._stop_with = signal.SIGTERM

    def _worker_pids(self) -> set[int]:
        return {process.pid for process in self.processes if process.pid is not None}

    def init_processes(self) -> None:
        super().init_processes()
        self._pids = self._worker_pids()

    def keep_subprocess_alive(self) -> None:
        # uvicorn replaces a worker that died or hung; the sessions it last counted must not outlive it
        before = self._pids | self._worker_pids()
        super().keep_subprocess_alive()
        self._pids = self._worker_pids()
        if self._metrics_dir is not None:
            self._exited |= before - self._pids
            self._exited = {pid for pid in self._exited if not server_metrics.worker_exited(self._metrics_dir, pid)}

    def handle_int(self) -> None:
        # uvicorn passes Ctrl-C on as a SIGTERM, which a worker takes as the start of a drain
        self._stop_with = signal.SIGINT
        super().handle_int()

    def terminate_all(self) -> None:
        # Windows has no signal to send one process: uvicorn's Ctrl-Break turns into SIGTERM, and Ctrl-C reaches every
        # process of the console
        if self._stop_with == signal.SIGTERM or sys.platform == "win32":
            super().terminate_all()
            return
        for process in self.processes:
            if process.process.exitcode is None:
                os.kill(process.pid, signal.SIGINT)

    def join_all(self) -> None:
        # The workers drain after the SIGTERM uvicorn passed on, and uvicorn would wait on them without reading another
        # signal. A second SIGTERM, or Ctrl-C, is passed on too, so they stop now, as one process does. On Windows uvicorn
        # sends a console Ctrl-Break in place of SIGTERM, which reaches this process as well, so that one is no request.
        for process in self.processes:
            while process.process.exitcode is None:
                process.process.join(0.5)
                self._pass_stops_on()

    def _pass_stops_on(self) -> None:
        while self.signal_queue:  # pop, since the signal handler appends between any two steps
            sig = self.signal_queue.pop()
            if sig in (signal.SIGINT, signal.SIGTERM):
                self._stop_with = sig
                self.terminate_all()
