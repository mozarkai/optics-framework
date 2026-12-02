"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, bearer token, exposure warning."""
import hmac
import ipaddress
import json
import os
from typing import Any

from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, PlainTextResponse

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_manager import validate_session_limits


ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
OPEN_PATHS = frozenset({"/", "/health"})
ENV_API_TOKENS = "OPTICS_API_TOKENS"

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
    """Legacy shared token from OPTICS_API_TOKEN; none by default."""
    return os.environ.get(ENV_API_TOKEN, "").strip()


def api_tokens() -> dict[str, str]:
    """Caller tokens from OPTICS_API_TOKENS, formatted as a JSON token-to-caller mapping."""
    raw = os.environ.get(ENV_API_TOKENS, "").strip()
    if not raw:
        return {}

    try:
        configured = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OpticsError(
            Code.E0501,
            f"{ENV_API_TOKENS} must contain a valid JSON object",
        ) from exc

    if not isinstance(configured, dict):
        raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} must be a JSON object")
    if not configured:
        raise OpticsError(
            Code.E0501,
            f"{ENV_API_TOKENS} must contain at least one token",
        )

    tokens = {}
    for token, caller_id in configured.items():
        if not isinstance(token, str) or not token.strip():
            raise OpticsError(Code.E0501, "API tokens must be non-empty strings")
        if not isinstance(caller_id, str) or not caller_id.strip():
            raise OpticsError(Code.E0501, "API caller IDs must be non-empty strings")

        normalized_token = token.strip()
        if normalized_token in tokens:
            raise OpticsError(Code.E0501, "Duplicate API tokens after whitespace normalization")

        tokens[normalized_token] = caller_id.strip()

    return tokens


class TokenGuard:
    """Authenticate requests using per-caller tokens or the legacy shared bearer token."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] in OPEN_PATHS:
            await self.app(scope, receive, send)
            return

        configured_tokens = api_tokens()
        authenticated, caller_id = self._authenticate(scope, configured_tokens)

        if not authenticated:
            response = JSONResponse(
                {"detail": "Not authenticated"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return

        # Starlette exposes this ASGI state through request.state.
        scope.setdefault("state", {})["caller_id"] = caller_id
        scope["state"]["multi_caller"] = bool(configured_tokens)
        await self.app(scope, receive, send)

    @staticmethod
    def _authenticate(
        scope: Any, configured_tokens: dict[str, str]
    ) -> tuple[bool, str | None]:
        # Multi-caller mode takes precedence over the legacy shared token.
        scheme, _, given = Headers(scope=scope).get("authorization", "").partition(" ")
        given = given.strip()

        if configured_tokens:
            if scheme.lower() != "bearer":
                return False, None

            matched_caller = None
            for expected_token, caller_id in configured_tokens.items():
                if hmac.compare_digest(given.encode(), expected_token.encode()):
                    matched_caller = caller_id

            if matched_caller is not None:
                return True, matched_caller

            return False, None

        # Preserve unauthenticated mode when neither token configuration exists.
        token = api_token()
        if not token:
            return True, None

        if scheme.lower() != "bearer":
            return False, None

        if hmac.compare_digest(given.encode(), token.encode()):
            return True, "default"

        return False, None

def add_http_guards(app: Any) -> None:
    """Add the bearer token, the CORS allowlist and the Host check to a Starlette/FastAPI app."""
    # Validate token configuration at startup, not on the first request.
    api_tokens()
    validate_session_limits()
    # Added first, so it runs inside CORS: a preflight is answered without a token and a 401 keeps its CORS headers.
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
