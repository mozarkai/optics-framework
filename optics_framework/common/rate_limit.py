"""Per-caller request limits and failed-sign-in throttling for the HTTP servers.

Off until ``OPTICS_RATE_LIMIT``, ``OPTICS_RATE_LIMIT_READS`` or ``OPTICS_AUTH_FAIL_LIMIT`` is set. Counts live in this
process only, so several workers each count on their own.
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from starlette.responses import JSONResponse

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

ENV_RATE_LIMIT = "OPTICS_RATE_LIMIT"
ENV_READ_LIMIT = "OPTICS_RATE_LIMIT_READS"
ENV_AUTH_FAIL_LIMIT = "OPTICS_AUTH_FAIL_LIMIT"
_MAX_KEYS = 4096
# What a screen that polls asks for. The two event streams are not here: a client that reconnects in a loop must count.
_READ_ROUTES = frozenset({"screenshot", "screen_elements", "source", "elements", "variables", "driver-id", "logs"})
_LIMIT = re.compile(
    r"(?P<count>[1-9]\d{0,8})\s*/\s*(?P<unit>s|sec|secs|second|seconds|"
    r"m|min|mins|minute|minutes|h|hr|hrs|hour|hours)",
    re.IGNORECASE,
)
_UNIT_S = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
}
_now: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class Limit:
    """How many events a bucket holds, and how long it takes to refill that many."""

    capacity: int
    window_s: float
    bucket: str = ""

    @property
    def refill_per_s(self) -> float:
        return self.capacity / self.window_s

    def wait_s(self, tokens: float) -> int:
        """Whole seconds until a bucket that holds ``tokens`` holds one again."""
        return max(1, math.ceil((1.0 - tokens) / self.refill_per_s))


def parse_limit(name: str) -> Limit | None:
    """Read ``N/unit`` from ``name``. Unset means off; a value that cannot be read raises ``E0501``."""
    text = os.environ.get(name, "").strip()
    if not text:
        return None
    match = _LIMIT.fullmatch(text)
    # IGNORECASE folds Unicode, so a unit such as "ſ" (long s) matches "s" without being a key of _UNIT_S.
    unit_s = _UNIT_S.get(match.group("unit").lower()) if match else None
    if match is None or unit_s is None:
        raise OpticsError(Code.E0501, f"{name} must be N/unit such as 120/min, not {text!r}")
    return Limit(int(match.group("count")), float(unit_s))


def validate() -> None:
    """Refuse to start when a limit variable is set to a value that cannot be read."""
    parse_limit(ENV_RATE_LIMIT)
    parse_limit(ENV_READ_LIMIT)
    parse_limit(ENV_AUTH_FAIL_LIMIT)


class _Buckets:
    """A token bucket per key. A key it does not hold has a full bucket; when full, the least recent key makes room."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def wait_s(self, key: str, limit: Limit, now: float) -> int | None:
        """Seconds until ``key`` has a token again; ``None`` while it has one."""
        with self._lock:
            tokens = self._tokens(key, limit, now)
        return None if tokens >= 1.0 else limit.wait_s(tokens)

    def take(self, key: str, limit: Limit, now: float) -> int | None:
        """Spend one token of ``key``; with none left, the seconds until there is one."""
        with self._lock:
            tokens = self._tokens(key, limit, now)
            spent = tokens >= 1.0
            self._held[key] = (tokens - 1.0 if spent else tokens, now)
            self._held.move_to_end(key)
            if len(self._held) > _MAX_KEYS:
                self._held.popitem(last=False)
        return None if spent else limit.wait_s(tokens)

    def _tokens(self, key: str, limit: Limit, now: float) -> float:
        held = self._held.get(key)
        if held is None:
            return float(limit.capacity)
        tokens, updated = held
        return min(float(limit.capacity), tokens + max(0.0, now - updated) * limit.refill_per_s)


_requests = _Buckets()
_reads = _Buckets()
_failures = _Buckets()


def _client_address(scope: Any) -> str:
    client = scope.get("client")
    return str(client[0]) if client and client[0] else "unknown"


def _too_many(wait_s: int) -> JSONResponse:
    return JSONResponse({"detail": "Too many requests"}, status_code=429, headers={"Retry-After": str(wait_s)})


def _is_read(scope: Any) -> bool:
    """A GET of a route that only looks at a session, such as ``/v1/sessions/<id>/screenshot``."""
    parts = scope["path"].split("/")
    return scope["method"] == "GET" and len(parts) == 5 and parts[1:3] == ["v1", "sessions"] and parts[4] in _READ_ROUTES


class _LimitGuard:
    """Pass a request on untouched while its limit is unset or the path is open; otherwise apply ``limited``."""

    env: str

    def __init__(self, app: Any, open_paths: frozenset[str] = frozenset()) -> None:
        self.app = app
        self.open_paths = open_paths

    def limit_for(self, _scope: Any) -> Limit | None:
        """The limit this request counts against; ``None`` while that limit is off. A subclass may choose by route."""
        return parse_limit(self.env)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] in self.open_paths:
            await self.app(scope, receive, send)
            return
        try:
            limit = self.limit_for(scope)
        except OpticsError as e:
            internal_logger.error("Refusing a request: %s", e)
            await JSONResponse({"detail": "The server's rate limit is misconfigured"}, status_code=500)(scope, receive, send)
            return
        if limit is None:
            await self.app(scope, receive, send)
            return
        await self.limited(scope, receive, send, limit)

    async def limited(self, scope: Any, receive: Any, send: Any, limit: Limit) -> None:
        raise NotImplementedError


class AuthThrottle(_LimitGuard):
    """Count each 401 against the client address; an address out of tries gets 429 before its token is read.

    A good token neither counts nor clears the count, so a guesser cannot tell a right token from a wrong one while
    locked. It runs outside the token guard and reads its answer, so the token guard knows nothing of it.
    """

    env = ENV_AUTH_FAIL_LIMIT

    async def limited(self, scope: Any, receive: Any, send: Any, limit: Limit) -> None:
        address = _client_address(scope)
        wait_s = _failures.wait_s(address, limit, _now())
        if wait_s is not None:
            await _too_many(wait_s)(scope, receive, send)
            return

        async def counting_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start" and message["status"] == 401:
                _failures.take(address, limit, _now())
            await send(message)

        await self.app(scope, receive, counting_send)


class RateLimit(_LimitGuard):
    """Count each request against the caller the token guard named, or the client address when it named none.

    The routes that only look at a session (``_READ_ROUTES``) count against ``OPTICS_RATE_LIMIT_READS`` once it is set,
    apart from every other request, so a screen that polls neither uses up ``OPTICS_RATE_LIMIT`` nor goes unlimited.
    Each budget keeps its own store, so callers of one cannot push the other's spent balances out. Without the read
    limit, those routes count against ``OPTICS_RATE_LIMIT`` like any request.
    """

    env = ENV_RATE_LIMIT

    def __init__(self, app: Any, caller: Callable[[], str | None], open_paths: frozenset[str] = frozenset()) -> None:
        super().__init__(app, open_paths)
        self.caller = caller

    def limit_for(self, scope: Any) -> Limit | None:
        reads = parse_limit(ENV_READ_LIMIT) if _is_read(scope) else None
        return replace(reads, bucket="reads") if reads else super().limit_for(scope)

    async def limited(self, scope: Any, receive: Any, send: Any, limit: Limit) -> None:
        name = self.caller()
        who = f"caller:{name}" if name else f"address:{_client_address(scope)}"
        wait_s = (_reads if limit.bucket == "reads" else _requests).take(who, limit, _now())
        if wait_s is not None:
            await _too_many(wait_s)(scope, receive, send)
            return
        await self.app(scope, receive, send)
