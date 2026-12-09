"""Per-caller request rate limits and failed-sign-in throttling for the HTTP surfaces.

Off until ``OPTICS_RATE_LIMIT`` or ``OPTICS_AUTH_FAIL_LIMIT`` is set. Counts live in this process
only: several workers each keep their own buckets. Open probe paths are never limited.
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.responses import JSONResponse

from optics_framework.common.error import Code, OpticsError

ENV_RATE_LIMIT = "OPTICS_RATE_LIMIT"
ENV_AUTH_FAIL_LIMIT = "OPTICS_AUTH_FAIL_LIMIT"
TOO_MANY = "Too many requests"
MISCONFIGURED = "The server's rate limit is misconfigured"
_MAX_BUCKETS = 4096
_LIMIT = re.compile(
    r"^(?P<count>[1-9]\d{0,8})\s*/\s*(?P<unit>s|sec|secs|second|seconds|"
    r"m|min|mins|minute|minutes|h|hr|hrs|hour|hours)$",
    re.IGNORECASE,
)
_UNIT_S = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
}


@dataclass(frozen=True)
class Limit:
    """How many events a bucket holds, and how long it takes to refill that many."""

    capacity: int
    window_s: float

    @property
    def refill_per_s(self) -> float:
        return self.capacity / self.window_s


@dataclass
class _Bucket:
    tokens: float
    updated: float


_lock = threading.Lock()
_requests: dict[str, _Bucket] = {}
_failures: dict[str, _Bucket] = {}
_now: Callable[[], float] = time.monotonic


def parse_limit(name: str, raw: str | None = None) -> Limit | None:
    """Read ``N/unit`` from ``name``. Unset means off; a value that cannot be read raises ``E0501``."""
    text = (os.environ.get(name, "") if raw is None else raw).strip()
    if not text:
        return None
    match = _LIMIT.fullmatch(text)
    if match is None:
        raise OpticsError(Code.E0501, f"{name} must be N/unit such as 120/min, not {text!r}")
    count = int(match.group("count"))
    window = float(_UNIT_S[match.group("unit").lower()])
    return Limit(count, window)


def validate() -> None:
    """Refuse to start when either limit variable is set to a value that cannot be read."""
    parse_limit(ENV_RATE_LIMIT)
    parse_limit(ENV_AUTH_FAIL_LIMIT)


def reset_for_tests() -> None:
    """Drop every bucket. Tests call this between cases."""
    with _lock:
        _requests.clear()
        _failures.clear()


def client_ip(scope: Any) -> str:
    client = scope.get("client")
    if client and client[0]:
        return str(client[0])
    return "unknown"


def auth_blocked(ip: str) -> int | None:
    """Seconds to wait when ``ip`` has no auth-failure tokens left; ``None`` when the request may try a token."""
    limit = parse_limit(ENV_AUTH_FAIL_LIMIT)
    if limit is None:
        return None
    with _lock:
        return _retry_if_empty(_failures, ip, limit, _now())


def note_auth_failure(ip: str) -> None:
    """Count one failed sign-in for ``ip``. Does not change a later good token's request quota."""
    limit = parse_limit(ENV_AUTH_FAIL_LIMIT)
    if limit is None:
        return
    with _lock:
        _consume(_failures, ip, limit, _now())


def take_request(key: str) -> int | None:
    """Spend one request token for ``key``. Returns ``Retry-After`` seconds when the bucket is empty."""
    limit = parse_limit(ENV_RATE_LIMIT)
    if limit is None:
        return None
    with _lock:
        return _consume(_requests, key, limit, _now())


def _bucket(store: dict[str, _Bucket], key: str, limit: Limit, now: float) -> _Bucket | None:
    """The caller's bucket, or ``None`` when the store is full and this key is new.

    Exhausted buckets stay until their window ends. A flood of new keys cannot reset them.
    """
    bucket = store.get(key)
    if bucket is not None:
        elapsed = max(0.0, now - bucket.updated)
        bucket.tokens = min(float(limit.capacity), bucket.tokens + elapsed * limit.refill_per_s)
        bucket.updated = now
        return bucket
    if len(store) >= _MAX_BUCKETS:
        _drop_idle(store, now, limit.window_s)
    if len(store) >= _MAX_BUCKETS:
        return None
    created = _Bucket(tokens=float(limit.capacity), updated=now)
    store[key] = created
    return created


def _drop_idle(store: dict[str, _Bucket], now: float, window_s: float) -> None:
    """Remove buckets whose window has fully elapsed. Live and exhausted quotas stay."""
    stale = [key for key, bucket in store.items() if now - bucket.updated >= window_s]
    for key in stale:
        store.pop(key, None)


def _retry_after(bucket: _Bucket, limit: Limit) -> int:
    missing = 1.0 - bucket.tokens
    if missing <= 0 or limit.refill_per_s <= 0:
        return 1
    return max(1, int(math.ceil(missing / limit.refill_per_s)))


def _overflow_retry(store: dict[str, _Bucket], limit: Limit, now: float) -> int:
    """How long until some held bucket can be dropped or refill a token."""
    waits: list[float] = []
    for bucket in store.values():
        waits.append(max(0.0, limit.window_s - (now - bucket.updated)))
        if bucket.tokens < 1.0:
            waits.append(float(_retry_after(bucket, limit)))
    if not waits:
        return 1
    return max(1, int(math.ceil(min(waits))))


def _retry_if_empty(store: dict[str, _Bucket], key: str, limit: Limit, now: float) -> int | None:
    if key not in store:
        if len(store) >= _MAX_BUCKETS:
            _drop_idle(store, now, limit.window_s)
        if key not in store and len(store) >= _MAX_BUCKETS:
            # Under a flood, new addresses wait with everyone else; existing locks stay.
            return _overflow_retry(store, limit, now)
        return None
    bucket = _bucket(store, key, limit, now)
    if bucket is None:
        return _overflow_retry(store, limit, now)
    if bucket.tokens >= 1.0:
        return None
    return _retry_after(bucket, limit)


def _consume(store: dict[str, _Bucket], key: str, limit: Limit, now: float) -> int | None:
    bucket = _bucket(store, key, limit, now)
    if bucket is None:
        return _overflow_retry(store, limit, now)
    if bucket.tokens < 1.0:
        return _retry_after(bucket, limit)
    bucket.tokens -= 1.0
    return None


def _reject(retry_after: int) -> JSONResponse:
    return JSONResponse(
        {"detail": TOO_MANY},
        status_code=429,
        headers={"Retry-After": str(retry_after)},
    )


class RateLimit:
    """Count each request against the named caller, or the client address when the request has none.

    Runs inside the token guard so ``caller`` can read the name that guard set. Auth-failure
    throttling lives in the token guard and calls :func:`auth_blocked` / :func:`note_auth_failure`.
    """

    def __init__(
        self,
        app: Any,
        open_paths: frozenset[str] = frozenset(),
        caller: Callable[[], str | None] | None = None,
    ) -> None:
        self.app = app
        self.open_paths = open_paths
        self.caller = caller or (lambda: None)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") in self.open_paths:
            await self.app(scope, receive, send)
            return
        try:
            limit = parse_limit(ENV_RATE_LIMIT)
        except OpticsError:
            await JSONResponse({"detail": MISCONFIGURED}, status_code=500)(scope, receive, send)
            return
        if limit is None:
            await self.app(scope, receive, send)
            return
        name = self.caller()
        key = f"id:{name}" if name else f"ip:{client_ip(scope)}"
        try:
            retry = take_request(key)
        except OpticsError:
            await JSONResponse({"detail": MISCONFIGURED}, status_code=500)(scope, receive, send)
            return
        if retry is not None:
            await _reject(retry)(scope, receive, send)
            return
        await self.app(scope, receive, send)
