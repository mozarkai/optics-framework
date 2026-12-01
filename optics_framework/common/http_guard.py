"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, bearer token, caller identity, rate limiting, exposure warning."""
import hmac
import ipaddress
import os
import time
import threading
from typing import Any, Optional

from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, PlainTextResponse

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
ENV_API_KEYS = "OPTICS_API_KEYS"  # nosec B105 - an env var name, not a secret
ENV_MAX_SESSIONS = "OPTICS_MAX_SESSIONS_PER_CALLER"
ENV_RATE_LIMIT = "OPTICS_RATE_LIMIT"
OPEN_PATHS = frozenset({"/", "/health"})
CALLER_ANONYMOUS = "__anonymous__"
CALLER_SHARED_TOKEN = "__shared_token__"


def _hostname(host: str) -> str:
    if host.startswith("["):
        return host[1:host.find("]")] if "]" in host else host
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def is_loopback(host: str) -> bool:
    name = _hostname(host.strip()).lower()
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return name == "localhost" or name.endswith(".localhost")


def cors_origins() -> list[str]:
    """Browser origins allowed to call the server, from ``OPTICS_CORS_ORIGINS``; none by default."""
    origins = [origin.strip() for origin in os.environ.get(ENV_CORS_ORIGINS, "").split(",") if origin.strip()]
    if "*" in origins:
        raise OpticsError(Code.E0501, f"{ENV_CORS_ORIGINS} must list origins, not '*': any web page could drive the server")
    return origins


def allowed_hosts() -> list[str]:
    """Host names answered besides loopback names, from ``OPTICS_ALLOWED_HOSTS``; any entry turns the Host check on."""
    return [host.strip().lower() for host in os.environ.get(ENV_ALLOWED_HOSTS, "").split(",") if host.strip()]


class HostGuard:
    """Refuse a request whose Host header is not a loopback name or an allowed host.

    Without it, a web page can rebind its own domain to 127.0.0.1 and drive the server. The check runs on a
    loopback-bound server, and on any server once ``OPTICS_ALLOWED_HOSTS`` is set, such as one in a container
    published on the host's loopback.
    """

    def __init__(self, app: Any, hosts: list[str]) -> None:
        self.app = app
        self.hosts = frozenset(hosts)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and self._refuses(scope):
            await PlainTextResponse("Misdirected Request", status_code=421)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _refuses(self, scope: Any) -> bool:
        host = Headers(scope=scope).get("host", "")
        if is_loopback(host):
            return False
        if self.hosts:
            return _hostname(host.strip()).lower() not in self.hosts
        server = scope.get("server")
        return bool(server) and is_loopback(str(server[0]))


def api_token() -> str:
    """Token a request must send as ``Authorization: Bearer``, from ``OPTICS_API_TOKEN``; none by default."""
    return os.environ.get(ENV_API_TOKEN, "").strip()


def api_keys() -> dict[str, str]:
    """Per-caller API keys from ``OPTICS_API_KEYS`` (format: ``name:key,name:key``); empty by default.

    When set, each bearer token identifies a caller by name. Takes precedence over the shared ``OPTICS_API_TOKEN``.
    """
    raw = os.environ.get(ENV_API_KEYS, "").strip()
    if not raw:
        return {}
    keys: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if ":" not in entry:
            continue
        name, _, key = entry.partition(":")
        name, key = name.strip(), key.strip()
        if name and key:
            keys[name] = key
    return keys


def max_sessions_per_caller() -> int:
    """Maximum sessions one caller may hold open, from ``OPTICS_MAX_SESSIONS_PER_CALLER``; 0 (unlimited) by default."""
    try:
        return max(0, int(os.environ.get(ENV_MAX_SESSIONS, "0").strip()))
    except ValueError:
        return 0


def rate_limit() -> int:
    """Maximum requests per minute per caller, from ``OPTICS_RATE_LIMIT``; 0 (unlimited) by default."""
    try:
        return max(0, int(os.environ.get(ENV_RATE_LIMIT, "0").strip()))
    except ValueError:
        return 0


def identify_caller(scope: Any) -> str:
    """Return the caller name for a request: the API key's name, the shared-token sentinel, or anonymous."""
    if scope.get("path") in OPEN_PATHS:
        return CALLER_ANONYMOUS
    scheme, _, given = Headers(scope=scope).get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not given.strip():
        return CALLER_ANONYMOUS
    given_bytes = given.strip().encode()
    for name, key in api_keys().items():
        if hmac.compare_digest(given_bytes, key.encode()):
            return name
    token = api_token()
    if token and hmac.compare_digest(given_bytes, token.encode()):
        return CALLER_SHARED_TOKEN
    return CALLER_ANONYMOUS


class _RateLimiter:
    """Per-caller sliding-window rate limiter (requests per minute)."""

    def __init__(self) -> None:
        self._windows: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allows(self, caller: str, limit: int) -> bool:
        if limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            window = self._windows.get(caller)
            if window is None:
                window = []
                self._windows[caller] = window
            while window and window[0] < cutoff:
                window.pop(0)
            if len(window) >= limit:
                return False
            window.append(now)
            return True


_rate_limiter = _RateLimiter()


class TokenGuard:
    """Authenticate requests and identify callers.

    Supports two modes:
    - ``OPTICS_API_KEYS``: per-caller keys (``name:key,...``), each identifying a caller by name.
    - ``OPTICS_API_TOKEN``: single shared token (backward compatible); the caller is ``__shared_token__``.

    When both are set, ``OPTICS_API_KEYS`` takes precedence. The health check stays open for probes.
    The identified caller name is stored in ``scope["state"]["caller"]``.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["path"] in OPEN_PATHS:
            scope.setdefault("state", {})["caller"] = CALLER_ANONYMOUS
            await self.app(scope, receive, send)
            return
        keys = api_keys()
        token = api_token()
        if not keys and not token:
            scope.setdefault("state", {})["caller"] = CALLER_ANONYMOUS
            await self.app(scope, receive, send)
            return
        caller = identify_caller(scope)
        if caller == CALLER_ANONYMOUS:
            response = JSONResponse({"detail": "Not authenticated"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        scope.setdefault("state", {})["caller"] = caller
        await self.app(scope, receive, send)


class RateLimitGuard:
    """Refuse a request when the caller has exceeded their per-minute rate limit."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("path") not in OPEN_PATHS:
            limit = rate_limit()
            if limit > 0:
                caller = scope.get("state", {}).get("caller", CALLER_ANONYMOUS)
                if not _rate_limiter.allows(caller, limit):
                    response = JSONResponse({"detail": "Rate limit exceeded"}, status_code=429)
                    await response(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def add_http_guards(app: Any) -> None:
    """Add the bearer token, the CORS allowlist, the Host check and the rate limiter to a Starlette/FastAPI app."""
    # Innermost to outermost: rate limiter runs after auth (needs caller), auth runs inside CORS.
    app.add_middleware(RateLimitGuard)
    app.add_middleware(TokenGuard)
    origins = cors_origins()
    if origins:
        app.add_middleware(
            CORSMiddleware, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
        )
    app.add_middleware(HostGuard, hosts=allowed_hosts())


def warn_if_exposed(server: str, host: str) -> None:
    """Warn that a server bound beyond loopback has no authentication of its own."""
    if not is_loopback(host):
        internal_logger.warning(
            "%s listens on %s with no authentication: anyone who can reach it can drive its devices "
            "and browsers. Set OPTICS_API_KEYS or OPTICS_API_TOKEN, put it behind an authenticating "
            "gateway, or add a network policy.", server, host,
        )
