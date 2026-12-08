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
from optics_framework.common.http_guard import warn_if_exposed
from optics_framework.common.logging_config import internal_logger
from optics_framework.helper import serve_worker, updates

# Local console format for optics serve only (keeps global logging_config unchanged)
CONSOLE_FORMAT = "%(levelname)s | %(asctime)s | pid=%(process)d | %(name)s:%(funcName)s:%(lineno)d | %(message)s"

APP_STRING = "optics_framework.common.expose_api:app"

# uvicorn's Windows workers share one socket, and one of them can wait in accept() until another client connects; logged
# when the workers cannot take turns to accept (``serve_worker.locked_accept_supported``).
WINDOWS_WORKERS_WARNING = (
    "optics serve --workers %d on Windows: a worker can wait until another client connects, and a request on a "
    "session's kept-alive connection to it gets no reply meanwhile. On Windows, run one worker per port behind a "
    "proxy instead: https://github.com/mozarkai/optics-framework/issues/2013"
)


def _apply_optics_logging_to_uvicorn() -> None:
    """Copy the project's console handlers to uvicorn/gunicorn and root loggers.

    This ensures uvicorn access/error logs follow the same rich formatter used
    by the Optics Framework internal logger.
    """
    try:
        handlers = (
            internal_logger.handlers[:]
            if internal_logger and internal_logger.handlers
            else []
        )
        if not handlers:
            return

        # Attach handlers to commonly-used server loggers
        server_loggers = (
            "uvicorn.access",
            "uvicorn.error",
            "uvicorn",
        )
        for name in server_loggers:
            lg = logging.getLogger(name)
            # Replace existing handlers so uvicorn's default formatting isn't used
            lg.handlers = list(handlers)
            # Use the first handler's level as the logger level if available
            try:
                lg.setLevel(handlers[0].level)
            except (AttributeError, IndexError, ValueError, TypeError) as e:
                internal_logger.debug("Failed to set logger level for %s: %s", name, e)
                lg.setLevel(logging.DEBUG)
            lg.propagate = False

        # Also ensure the root logger uses the same handlers so other libraries
        # emit consistently formatted logs.
        root = logging.getLogger()
        root.handlers = list(handlers)
        root.setLevel(logging.DEBUG)
    except (AttributeError, RuntimeError, OSError, TypeError, ValueError) as e:
        # If anything goes wrong, fall back to default logging behaviour and log debug
        try:
            internal_logger.debug("Error applying optics logging to uvicorn: %s", e)
        except Exception:
            print("Error applying optics logging to uvicorn, and internal_logger is unavailable.")


def run_uvicorn_server(host: str = "127.0.0.1", port: int = 8000, workers: int = 1):
    """
    Run the Optics Framework API server using uvicorn.

    Args:
        host (str, optional): Host address. Defaults to "127.0.0.1".
        port (int, optional): Port number. Defaults to 8000.
        workers (int, optional): Number of worker processes. Defaults to 1.
    """
    # Apply Optics logging handlers to uvicorn so access/error logs match
    _apply_optics_logging_to_uvicorn()
    warn_if_exposed("optics serve", host)
    updates.refresh_in_background("serve", then=internal_logger.warning)

    # Provide a uvicorn logging config that uses the project's console format
    # This helps ensure the master and worker startup logs use the same formatting.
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
        "loggers": {
            "uvicorn": {"handlers": ["console"], "level": "DEBUG"},
            "uvicorn.error": {"handlers": ["console"], "level": "ERROR"},
            "uvicorn.access": {"handlers": ["console"], "level": "INFO"},
        },
        "root": {"handlers": ["console"], "level": "DEBUG"},
    }

    options = {"host": host, "port": port, "log_level": "debug", "access_log": True, "log_config": log_config}
    if workers > 1:
        _serve_workers(options, workers)
        return
    _serve_one_process(options)


def _read_server_ops() -> tuple[int, float]:
    from optics_framework.common.server_ops import drain_timeout_s, max_sessions

    try:
        return max_sessions(), drain_timeout_s()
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
    _, timeout_s = _read_server_ops()  # a bad value stops the server before any worker starts
    accept_lock = None
    if sys.platform == "win32":
        if serve_worker.locked_accept_supported():
            accept_lock = f"optics-serve-accept-{os.getpid()}"
            options = {**options, "loop": serve_worker.LOCKED_ACCEPT_LOOP}
        else:
            internal_logger.warning(WINDOWS_WORKERS_WARNING, workers)
    config = uvicorn.Config(APP_STRING, workers=workers, **options)
    with server_metrics.shared_by_workers() as metrics_dir:
        target = functools.partial(serve_worker.serve, config, timeout_s, accept_lock)
        try:
            _Workers(config, target, [config.bind_socket()], metrics_dir).run()
        except KeyboardInterrupt:
            pass


class _Workers(Multiprocess):
    """uvicorn's supervisor, which passes a second SIGTERM on to draining workers and forgets the sessions of one that exits."""

    def __init__(self, config: uvicorn.Config, target: Callable[[Optional[list[socket.socket]]], None],
                 sockets: list[socket.socket], metrics_dir: Optional[str]) -> None:
        super().__init__(config, target, sockets)
        self._metrics_dir = metrics_dir
        self._pids: set[int] = set()

    def keep_subprocess_alive(self) -> None:
        # uvicorn replaces a worker that died or hung; the sessions it last counted must not outlive it
        super().keep_subprocess_alive()
        pids = {process.pid for process in self.processes if process.pid is not None}
        if self._metrics_dir is not None:
            for pid in self._pids - pids:
                server_metrics.worker_exited(self._metrics_dir, pid)
        self._pids = pids

    def join_all(self) -> None:
        # The workers drain after the SIGTERM uvicorn passed on, and uvicorn would wait on them without reading another
        # signal. A second SIGTERM, or Ctrl-C, is passed on too, so they stop now, as one process does. On Windows uvicorn
        # sends a console Ctrl-Break in place of SIGTERM, which reaches this process as well, so that one is no request.
        for process in self.processes:
            while process.process.exitcode is None:
                process.process.join(0.5)
                if self._stop_requested():
                    self.terminate_all()

    def _stop_requested(self) -> bool:
        requested = False
        while self.signal_queue:  # pop, since the signal handler appends between any two steps
            requested |= self.signal_queue.pop() in (signal.SIGINT, signal.SIGTERM)
        return requested
