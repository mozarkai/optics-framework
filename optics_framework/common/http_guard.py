"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, bearer token, exposure warning."""
import hmac
import ipaddress
import os
from fnmatch import fnmatchcase
from typing import Any

from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, PlainTextResponse

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
OPEN_PATHS = frozenset({"/", "/health"})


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
    """Host names answered besides loopback names, from ``OPTICS_ALLOWED_HOSTS``; any entry turns the Host check on.

    An entry may be a pattern such as ``*.example.com``, as fastmcp's own check reads it. A wildcard must keep a
    domain after it: ``*`` or ``*.com`` would answer every host, or a whole top-level domain, and is refused.
    """
    hosts = [host.strip().lower() for host in os.environ.get(ENV_ALLOWED_HOSTS, "").split(",") if host.strip()]
    if broad := [host for host in hosts if _too_broad(host)]:
        raise OpticsError(
            Code.E0501, f"{ENV_ALLOWED_HOSTS} wildcards must keep a domain, such as '*.example.com': {', '.join(broad)}"
        )
    return hosts


def _too_broad(pattern: str) -> bool:
    # ponytail: two labels after the wildcard, so '*.co.uk' still passes; a public-suffix list if that matters
    tail = _hostname(pattern).rsplit("*", 1)[-1] if "*" in pattern else "a.b"
    return len([label for label in tail.split(".") if label]) < 2


class HostGuard:
    """Refuse a request whose Host header is not a loopback name or an allowed host.

    Without it, a web page can rebind its own domain to 127.0.0.1 and drive the server. The check runs on a
    loopback-bound server, and on any server once ``OPTICS_ALLOWED_HOSTS`` is set, such as one in a container
    published on the host's loopback. The variable is read on each request, as the token is.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and self._refuses(scope):
            await PlainTextResponse("Misdirected Request", status_code=421)(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _refuses(scope: Any) -> bool:
        host = Headers(scope=scope).get("host", "")
        if is_loopback(host):
            return False
        if hosts := allowed_hosts():
            name = _hostname(host.strip()).lower()
            return not any(fnmatchcase(name, _hostname(pattern)) for pattern in hosts)
        server = scope.get("server")
        return bool(server) and is_loopback(str(server[0]))


def api_token() -> str:
    """Token a request must send as ``Authorization: Bearer``, from ``OPTICS_API_TOKEN``; none by default."""
    return os.environ.get(ENV_API_TOKEN, "").strip()


class TokenGuard:
    """Refuse a request without the ``OPTICS_API_TOKEN`` bearer token; the health check stays open for probes.

    The token is read on each request, so the guard is always installed and does nothing while the variable is unset.
    """

    def __init__(self, app: Any, open_paths: frozenset[str] = OPEN_PATHS) -> None:
        self.app = app
        self.open_paths = open_paths

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and self._refuses(scope):
            response = JSONResponse({"detail": "Not authenticated"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _refuses(self, scope: Any) -> bool:
        token = api_token()
        if not token or scope["path"] in self.open_paths:
            return False
        scheme, _, given = Headers(scope=scope).get("authorization", "").partition(" ")
        return scheme.lower() != "bearer" or not hmac.compare_digest(given.strip().encode(), token.encode())


def http_guards(open_paths: frozenset[str] = OPEN_PATHS, expose_headers: tuple[str, ...] = ()) -> list[Middleware]:
    """The Host check, the CORS allowlist and the bearer token, outermost first, for any Starlette app."""
    allowed_hosts()  # a bad value stops the server at startup, not at its first request
    origins = cors_origins()
    cors = [Middleware(
        CORSMiddleware, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
        expose_headers=expose_headers,
    )] if origins else []
    # The token runs inside CORS: a preflight is answered without a token and a 401 keeps its CORS headers.
    return [Middleware(HostGuard), *cors, Middleware(TokenGuard, open_paths=open_paths)]


def add_http_guards(app: Any) -> None:
    """Add ``http_guards`` to an app built before them, such as the FastAPI app of ``optics serve``."""
    for guard in reversed(http_guards()):  # the last one added runs outermost
        app.add_middleware(guard.cls, *guard.args, **guard.kwargs)


def warn_if_exposed(server: str, host: str) -> None:
    """Warn that a server bound beyond loopback has no authentication, or sends its token over plain HTTP."""
    if is_loopback(host):
        return
    if api_token():
        internal_logger.warning(
            "%s listens on %s over plain HTTP, so the API token travels in clear text. Reach it through TLS "
            "(a reverse proxy) or an encrypted tunnel.", server, host,
        )
        return
    internal_logger.warning(
        "%s listens on %s with no authentication: anyone who can reach it can drive its devices "
        "and browsers. Put it behind an authenticating gateway or a network policy.", server, host,
    )
