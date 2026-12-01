"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, bearer token, exposure warning."""
from contextvars import ContextVar
import hmac
import ipaddress
import json
import os
from typing import Any, Optional

from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, PlainTextResponse

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
ENV_API_TOKENS = "OPTICS_API_TOKENS"  # nosec B105 - an env var name, not a secret
ENV_MAX_SESSIONS = "OPTICS_MAX_SESSIONS"
ENV_MAX_SESSIONS_PER_CALLER = "OPTICS_MAX_SESSIONS_PER_CALLER"
ENV_SESSION_IDLE_TTL_S = "OPTICS_SESSION_IDLE_TTL_S"
DEFAULT_CALLER_ID = "default"
OPEN_PATHS = frozenset({"/", "/health"})
current_caller_id: ContextVar[Optional[str]] = ContextVar("optics_caller_id", default=None)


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


def _parse_token_pair(entry: str) -> tuple[str, str]:
    indices = [(entry.index(sep), sep) for sep in ("=", ":") if sep in entry]
    if not indices:
        raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} entries must be 'caller=token' or 'caller:token'")
    _, sep = min(indices)
    caller_id, _, token = entry.partition(sep)
    caller_id, token = caller_id.strip(), token.strip()
    if not caller_id or not token:
        raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} entries must have a non-empty caller and token")
    return caller_id, token


def api_tokens() -> dict[str, str]:
    """Per-caller tokens from ``OPTICS_API_TOKENS`` (``caller=token,...`` or JSON object); empty by default."""
    raw = os.environ.get(ENV_API_TOKENS, "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} must be valid JSON: {e}") from e
        if not isinstance(parsed, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) or not k.strip() or not v.strip()
            for k, v in parsed.items()
        ):
            raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} JSON must map non-empty caller strings to non-empty tokens")
        return {k.strip(): v.strip() for k, v in parsed.items()}
    return dict(_parse_token_pair(entry) for entry in raw.split(",") if entry.strip())


def has_api_auth() -> bool:
    """Return True when either ``OPTICS_API_TOKEN`` or ``OPTICS_API_TOKENS`` is configured."""
    return bool(api_token() or api_tokens())


def authenticate_token(given: str) -> Optional[str]:
    """Return the matching ``caller_id`` for a bearer token, or ``None`` if invalid."""
    candidate = given.strip().encode()
    if not candidate:
        return None
    matched_caller: Optional[str] = None
    for caller_id, token in api_tokens().items():
        if hmac.compare_digest(candidate, token.encode()):
            matched_caller = caller_id
    single = api_token()
    if single and hmac.compare_digest(candidate, single.encode()) and matched_caller is None:
        matched_caller = DEFAULT_CALLER_ID
    return matched_caller


def _positive_number_env(name: str, caster: type, label: str) -> Any:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        val = caster(raw)
    except ValueError as e:
        raise OpticsError(Code.E0501, f"{name} must be a positive {label}, got {raw!r}") from e
    if val <= 0:
        raise OpticsError(Code.E0501, f"{name} must be a positive {label}, got {val}")
    return val


def max_sessions() -> Optional[int]:
    """Global concurrent session limit from ``OPTICS_MAX_SESSIONS``; unlimited when unset."""
    return _positive_number_env(ENV_MAX_SESSIONS, int, "integer")


def max_sessions_per_caller() -> Optional[int]:
    """Per-caller concurrent session limit from ``OPTICS_MAX_SESSIONS_PER_CALLER``; unlimited when unset."""
    return _positive_number_env(ENV_MAX_SESSIONS_PER_CALLER, int, "integer")


def session_idle_ttl_s() -> Optional[float]:
    """Idle session timeout in seconds from ``OPTICS_SESSION_IDLE_TTL_S``; disabled when unset."""
    return _positive_number_env(ENV_SESSION_IDLE_TTL_S, float, "number")


class TokenGuard:
    """Refuse a request without a valid ``OPTICS_API_TOKEN`` / ``OPTICS_API_TOKENS`` bearer token.

    The health check stays open for probes. When a request is authenticated, ``scope["state"]["caller_id"]``
    is set so downstream endpoints can isolate sessions per caller.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            caller_id, refuses = self._authenticate(scope)
            if refuses:
                response = JSONResponse({"detail": "Not authenticated"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
            if caller_id is not None:
                scope.setdefault("state", {})["caller_id"] = caller_id
            token = current_caller_id.set(caller_id)
            try:
                await self.app(scope, receive, send)
            finally:
                current_caller_id.reset(token)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _authenticate(scope: Any) -> tuple[Optional[str], bool]:
        if not has_api_auth() or scope["path"] in OPEN_PATHS:
            return None, False
        scheme, _, given = Headers(scope=scope).get("authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return None, True
        caller_id = authenticate_token(given)
        return caller_id, caller_id is None


def add_http_guards(app: Any) -> None:
    """Add the bearer token, the CORS allowlist and the Host check to a Starlette/FastAPI app."""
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
