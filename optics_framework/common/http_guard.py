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
        # Patterns such as ``*.example.com``, read as fastmcp reads them, so one value means the same on both servers.
        self.hosts = frozenset(_hostname(host) for host in hosts)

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
            name = _hostname(host.strip()).lower()
            return not any(fnmatchcase(name, pattern) for pattern in self.hosts)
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


def http_guards(open_paths: frozenset[str] = OPEN_PATHS) -> list[Middleware]:
    """The Host check, the CORS allowlist and the bearer token, outermost first, for any Starlette app."""
    origins = cors_origins()
    cors = [Middleware(
        CORSMiddleware, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
        expose_headers=["mcp-session-id"],  # a browser MCP client reads its session from it
    )] if origins else []
    # The token runs inside CORS: a preflight is answered without a token and a 401 keeps its CORS headers.
    return [Middleware(HostGuard, hosts=allowed_hosts()), *cors, Middleware(TokenGuard, open_paths=open_paths)]


def add_http_guards(app: Any) -> None:
    """Add ``http_guards`` to an app built before them, such as the FastAPI app of ``optics serve``."""
    for guard in reversed(http_guards()):  # the last one added runs outermost
        app.add_middleware(guard.cls, *guard.args, **guard.kwargs)


def warn_if_exposed(server: str, host: str) -> None:
    """Warn that a server bound beyond loopback has no authentication of its own."""
    if not is_loopback(host):
        internal_logger.warning(
            "%s listens on %s with no authentication: anyone who can reach it can drive its devices "
            "and browsers. Put it behind an authenticating gateway or a network policy.", server, host,
        )
