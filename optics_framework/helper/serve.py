import logging
import uvicorn

from optics_framework.common.http_guard import check_http_guards, warn_if_exposed
from optics_framework.common.logging_config import internal_logger
from optics_framework.helper import updates

# Local console format for optics serve only (keeps global logging_config unchanged)
CONSOLE_FORMAT = "%(levelname)s | %(asctime)s | pid=%(process)d | %(name)s:%(funcName)s:%(lineno)d | %(message)s"

APP_STRING = "optics_framework.common.expose_api:app"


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


def run_uvicorn_server(host: str = "127.0.0.1", port: int = 8000, workers: int = 1):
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

    options = {"host": host, "port": port, "log_level": "debug", "access_log": True, "log_config": log_config}
    if workers != 1:
        _warn_multiworker_drain(workers)
        uvicorn.run(APP_STRING, workers=workers, **options)
        return
    _serve_one_process(options)


def _read_server_ops() -> tuple[int, float]:
    from optics_framework.common.server_ops import drain_timeout_s, max_sessions

    try:
        return max_sessions(), drain_timeout_s()
    except ValueError as e:
        raise SystemExit(f"optics serve: {e}") from e


def _warn_multiworker_drain(workers: int) -> None:
    from optics_framework.common.server_ops import ENV_DRAIN_TIMEOUT_S

    _, timeout_s = _read_server_ops()
    if timeout_s > 0:
        internal_logger.warning(
            "%s=%s applies only to a single worker; running with --workers %d stops workers immediately on SIGTERM.",
            ENV_DRAIN_TIMEOUT_S, timeout_s, workers,
        )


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
