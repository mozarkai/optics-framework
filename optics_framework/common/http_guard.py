"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, bearer token, exposure warning."""
import hmac
import ipaddress
import os
import re
import time
from contextvars import ContextVar
from typing import Any, Callable, Optional

from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, PlainTextResponse

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
ENV_API_TOKENS = "OPTICS_API_TOKENS"  # nosec B105 - an env var name, not a secret
DEFAULT_CALLER = "default"
OPEN_PATHS = frozenset({"/", "/health"})
SESSION_PATH = re.compile(r"^/v1/sessions/([^/]+)(?:/|$)")

# Who is making the request being served; None while no token is configured. Set by TokenGuard.
_caller: ContextVar[Optional[str]] = ContextVar("optics_caller", default=None)


def current_caller() -> Optional[str]:
    """The authenticated caller of the request being served, or None when the server asks for no token."""
    return _caller.get()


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


def api_callers() -> list[tuple[str, str]]:
    """The ``(caller, token)`` pairs the server accepts, from ``OPTICS_API_TOKENS`` and ``OPTICS_API_TOKEN``.

    ``OPTICS_API_TOKENS`` is ``name:token`` pairs separated by commas (``alice:tok1,ci:tok2``); ``OPTICS_API_TOKEN``
    stays a single caller named ``default``. A malformed entry or a repeated name or token raises ``E0501`` instead of
    being skipped: a skipped entry could leave the server open without a word.
    """
    callers: list[tuple[str, str]] = []
    single = api_token()
    if single:
        callers.append((DEFAULT_CALLER, single))
    for entry in os.environ.get(ENV_API_TOKENS, "").split(","):
        if not entry.strip():
            continue
        name, sep, token = entry.partition(":")
        name, token = name.strip(), token.strip()
        if not sep or not name or not token:
            raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} must be comma-separated name:token pairs")
        callers.append((name, token))
    names = [name for name, _ in callers]
    tokens = [token for _, token in callers]
    if len(set(names)) != len(names) or len(set(tokens)) != len(tokens):
        raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} and {ENV_API_TOKEN} must not repeat a caller name or a token")
    return callers


def auth_enabled() -> bool:
    """Whether the server asks for a token, from either variable."""
    return bool(api_callers())


def authenticate(authorization: str, callers: list[tuple[str, str]]) -> Optional[str]:
    """The caller whose token is in an ``Authorization`` header, or None; every token is compared, so timing says nothing."""
    scheme, _, given = authorization.partition(" ")
    if scheme.lower() != "bearer":
        return None
    given_bytes = given.strip().encode()
    found: Optional[str] = None
    for name, token in callers:
        if hmac.compare_digest(given_bytes, token.encode()):
            found = name
    return found


class TokenGuard:
    """Refuse a request without a configured bearer token and tell the rest of the request who made it.

    ``OPTICS_API_TOKEN`` names one caller, ``default``; ``OPTICS_API_TOKENS`` names several. The health check stays
    open for probes. The tokens are read on each request, so the guard is always installed and does nothing while
    neither variable is set.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        caller: Optional[str] = None
        callers = api_callers()
        if callers and scope["path"] not in OPEN_PATHS:
            caller = authenticate(Headers(scope=scope).get("authorization", ""), callers)
            if caller is None:
                response = JSONResponse({"detail": "Not authenticated"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
        scope.setdefault("state", {})["caller_id"] = caller
        marker = _caller.set(caller)
        try:
            await self.app(scope, receive, send)
        finally:
            _caller.reset(marker)


class SessionGuard:
    """Hide a session from every caller but the one that made it, and note that the session is in use.

    One check for every ``/v1/sessions/{id}/...`` route, so a route added later is covered too. Another caller's
    session answers ``404``, the same as a session that does not exist, so ids are not confirmed. With no token
    configured there are no callers to tell apart, and a session without an owner (one made in-process, not by a
    caller) stays open to every request, as before.
    """

    def __init__(self, app: Any, get_session: Callable[[str], Any]) -> None:
        self.app = app
        self.get_session = get_session

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            match = SESSION_PATH.match(scope["path"])
            session = self.get_session(match.group(1)) if match else None
            if session is not None:
                caller, owner = current_caller(), getattr(session, "owner", None)
                if caller is not None and owner is not None and owner != caller:
                    response = JSONResponse({"detail": "Session not found"}, status_code=404)
                    await response(scope, receive, send)
                    return
                session.last_active = time.monotonic()
        await self.app(scope, receive, send)


def add_http_guards(app: Any, get_session: Optional[Callable[[str], Any]] = None) -> None:
    """Add the bearer token, the CORS allowlist and the Host check to a Starlette/FastAPI app.

    Given ``get_session``, sessions also belong to the caller that made them (see ``SessionGuard``).
    """
    # SessionGuard goes first, so it runs inside TokenGuard and sees who the caller is.
    if get_session is not None:
        app.add_middleware(SessionGuard, get_session=get_session)
    # Next, so it runs inside CORS: a preflight is answered without a token and a 401 keeps its CORS headers.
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
            "and browsers. Put it behind an authenticating gateway or a network policy.", server, host,
        )
