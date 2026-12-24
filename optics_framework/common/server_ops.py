"""Probes, a session limit and a graceful drain, so ``optics serve`` can run behind a load balancer."""
import math
import os
import signal
import time
from types import FrameType
from typing import Callable, Literal, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from optics_framework.common.logging_config import internal_logger

ENV_MAX_SESSIONS = "OPTICS_MAX_SESSIONS"
ENV_MAX_SESSIONS_PER_DRIVER = "OPTICS_MAX_SESSIONS_PER_DRIVER"
ENV_DRAIN_TIMEOUT_S = "OPTICS_DRAIN_TIMEOUT_S"
ENV_KEEP_ALIVE_S = "OPTICS_KEEP_ALIVE_S"
UVICORN_KEEP_ALIVE_S = 5
RETRY_AFTER_S = 5
_DRIVER_NAMES = frozenset({"appium", "ble", "chrome", "playwright", "selenium", "tn3270"})

Readiness = Literal["ready", "full", "draining"]


def _env_number(name: str, cast: Callable[[str], float]) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return 0
    try:
        value = cast(raw)
    except ValueError:
        value = -1
    # nan would turn the drain off unnoticed and inf would never end it
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite number of 0 or more, not {raw!r}")
    return value


def max_sessions() -> int:
    """Sessions one process holds at once, from ``OPTICS_MAX_SESSIONS``; 0 (the default) is no limit."""
    return int(_env_number(ENV_MAX_SESSIONS, int))


def max_sessions_per_driver() -> dict[str, int]:
    """Positive driver limits, from comma-separated driver:limit pairs."""
    raw = os.environ.get(ENV_MAX_SESSIONS_PER_DRIVER, "").strip()
    if not raw:
        return {}
    limits: dict[str, int] = {}
    for entry in raw.split(","):
        driver, _, count = (part.strip() for part in entry.partition(":"))
        if driver not in _DRIVER_NAMES:
            names = ", ".join(sorted(_DRIVER_NAMES))
            raise ValueError(f"{ENV_MAX_SESSIONS_PER_DRIVER} expects driver:limit pairs for {names}; got {entry!r}")
        if driver in limits:
            raise ValueError(f"{ENV_MAX_SESSIONS_PER_DRIVER} lists driver '{driver}' twice")
        try:
            if not (count.isascii() and count.isdecimal()):
                raise ValueError
            limits[driver] = int(count)
        except ValueError as exc:
            raise ValueError(f"{ENV_MAX_SESSIONS_PER_DRIVER} needs a whole number of 0 or more for '{driver}'") from exc
    return {driver: cap for driver, cap in limits.items() if cap}


def drain_timeout_s() -> float:
    """Seconds a SIGTERM waits for open sessions to end, from ``OPTICS_DRAIN_TIMEOUT_S``; 0 (the default) stops at once."""
    return _env_number(ENV_DRAIN_TIMEOUT_S, float)


def keep_alive_s() -> float:
    """Seconds an idle kept-alive connection stays open, from ``OPTICS_KEEP_ALIVE_S``; 0 or unset is uvicorn's 5."""
    return _env_number(ENV_KEEP_ALIVE_S, float) or UVICORN_KEEP_ALIVE_S


class ServerState:
    """Whether this process takes new sessions: it stops when it is full or draining, and keeps serving open ones."""

    def __init__(self, in_use: Callable[[], int], limit: Callable[[], int]) -> None:
        self.in_use = in_use  # open sessions plus those still opening
        self._limit = limit
        self.draining = False

    def readiness(self) -> Readiness:
        if self.draining:
            return "draining"
        limit = self._limit()
        return "full" if limit and self.in_use() >= limit else "ready"

    def refuse_new_session(self) -> None:
        """Raise 503 with ``Retry-After`` while draining, so a client tries another instance."""
        if self.draining:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="The server is shutting down and takes no new sessions; start the session on another instance.",
                headers={"Retry-After": str(RETRY_AFTER_S)},
            )


def session_limit_reached(limit: int, driver: str | None = None) -> HTTPException:
    if driver is None:
        detail = f"The server holds its limit of {limit} sessions ({ENV_MAX_SESSIONS}); stop one or retry later."
    else:
        detail = (
            f"This start would exceed the capacity of driver '{driver}' "
            f"({ENV_MAX_SESSIONS_PER_DRIVER} sets a limit of {limit})."
        )
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=detail,
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )


class Liveness(BaseModel):
    status: Literal["alive"] = "alive"


class ReadinessResponse(BaseModel):
    status: Readiness


def add_probes(app: FastAPI, state: ServerState) -> None:
    """``/livez`` answers while the process serves; ``/readyz`` turns 503 when it is full or draining."""

    @app.get("/livez", tags=["probes"])
    async def livez() -> Liveness:
        return Liveness()

    @app.get(
        "/readyz",
        responses={503: {"model": ReadinessResponse, "description": "Full or draining: send new sessions elsewhere"}},
        tags=["probes"],
    )
    async def readyz(response: Response) -> ReadinessResponse:
        readiness = state.readiness()
        response.status_code = _readiness_status(readiness)
        return ReadinessResponse(status=readiness)


def probe_endpoints(state: ServerState) -> dict[str, Callable[[Request], Response]]:
    """The probes of ``add_probes`` by path, as plain Starlette endpoints for an app that is not FastAPI (HTTP MCP)."""

    def livez(_request: Request) -> Response:
        return JSONResponse(Liveness().model_dump())

    def readyz(_request: Request) -> Response:
        readiness = state.readiness()
        return JSONResponse(ReadinessResponse(status=readiness).model_dump(), status_code=_readiness_status(readiness))

    return {"/livez": livez, "/readyz": readyz}


def _readiness_status(readiness: Readiness) -> int:
    return status.HTTP_200_OK if readiness == "ready" else status.HTTP_503_SERVICE_UNAVAILABLE


# How long a drained server lets running requests finish, such as the stop of its last session or a probe.
DRAINED_GRACE_S = 5.0


class DrainingServer(uvicorn.Server):
    """A uvicorn server whose first SIGTERM drains: it keeps serving open sessions until they end or the timeout.

    A second signal during a drain, or its timeout, stops at once and cancels the requests still running; a Ctrl-C
    with no drain stops as plain uvicorn does. A drain that ends with every session ended lets running requests
    finish for up to ``DRAINED_GRACE_S``, since the event stream of an ended session ends by itself. The sessions are
    ended as at any shutdown.
    """

    def __init__(self, config: uvicorn.Config, state: ServerState, timeout_s: float) -> None:
        super().__init__(config)
        self._state = state
        self._timeout_s = timeout_s
        self._deadline: Optional[float] = None
        self._drain_logged = False

    def handle_exit(self, sig: int, frame: Optional[FrameType]) -> None:
        # Runs inside uvicorn's OS signal handler: only flip flags here, never acquire locks or log.
        self._state.draining = True
        if self._deadline is not None:
            self._stop_now()
        elif sig == signal.SIGTERM and self._timeout_s > 0:
            self._deadline = time.monotonic() + self._timeout_s
            return
        super().handle_exit(sig, frame)

    def _stop_now(self) -> None:
        # uvicorn otherwise waits on running requests without a bound; the lifespan shutdown still ends the sessions
        self.config.timeout_graceful_shutdown = 0

    async def on_tick(self, counter: int) -> bool:
        if self._deadline is not None and not self.should_exit:
            active = self._state.in_use()
            if not active:
                if self._drain_logged:
                    internal_logger.info("Drained: every session has ended; stopping.")
                self.config.timeout_graceful_shutdown = DRAINED_GRACE_S
                self.should_exit = True
            elif time.monotonic() >= self._deadline:
                internal_logger.warning("Drain timed out with %d open session(s); ending them.", active)
                self._stop_now()
                self.should_exit = True
            elif not self._drain_logged:
                self._drain_logged = True
                internal_logger.warning(
                    "SIGTERM: draining %d open session(s) for up to %ss; new sessions are refused. "
                    "Send SIGTERM again to stop now.", active, self._timeout_s,
                )
        return await super().on_tick(counter)
