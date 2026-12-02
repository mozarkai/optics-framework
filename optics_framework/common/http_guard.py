"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, caller auth, rate limit, size limit."""
from collections import deque
import contextvars
import hmac
import ipaddress
import math
import os
import threading
import time
from typing import Any

from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, PlainTextResponse

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
ENV_API_TOKENS = "OPTICS_API_TOKENS"  # nosec B105 - an env var name, not a secret
ENV_PROXY_USER_HEADER = "OPTICS_PROXY_USER_HEADER"
ENV_TRUSTED_PROXIES = "OPTICS_TRUSTED_PROXIES"
ENV_RATE_LIMIT_RPM = "OPTICS_RATE_LIMIT_RPM"
ENV_MAX_REQUEST_BYTES = "OPTICS_MAX_REQUEST_BYTES"
ENV_MAX_SESSIONS_PER_CALLER = "OPTICS_MAX_SESSIONS_PER_CALLER"
ENV_SESSION_IDLE_S = "OPTICS_SESSION_IDLE_S"
OPEN_PATHS = frozenset({"/", "/health"})
_DEFAULT_CALLER_NAME = "default"
_RATE_WINDOW_S = 60.0
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_AUTH_HEADERS = {"WWW-Authenticate": "Bearer"}

_CURRENT_CALLER: contextvars.ContextVar[str] = contextvars.ContextVar("optics_http_caller", default="")


def current_caller() -> str:
    """The authenticated caller id for the active HTTP request, or ``""`` when single-tenant/unauthenticated."""
    return _CURRENT_CALLER.get()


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


def positive_int_env(name: str) -> int:
    """Read an optional positive-integer limit from ``name``; empty or ``0`` disables the limit."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return 0
    try:
        value = int(raw)
    except ValueError as exc:
        raise OpticsError(Code.E0501, f"{name} must be a non-negative integer, got {raw!r}") from exc
    if value < 0:
        raise OpticsError(Code.E0501, f"{name} must be a non-negative integer, got {raw!r}")
    return value


def api_token() -> str:
    """Token a request must send as ``Authorization: Bearer`` or ``X-API-Key``, from ``OPTICS_API_TOKEN``."""
    return os.environ.get(ENV_API_TOKEN, "").strip()


def _parse_token_entry(entry: str) -> tuple[str, str]:
    caller, sep, token = entry.partition(":")
    caller, token = caller.strip(), token.strip()
    if not sep or not caller or not token:
        raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} entries must be '<caller>:<token>' with non-empty values")
    if any(ch.isspace() or ord(ch) < 32 for ch in caller):
        raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} caller name {caller!r} cannot contain whitespace or control characters")
    return caller, token


def _add_named_tokens(raw: str, tokens: dict[str, str], seen_tokens: set[str]) -> None:
    for item in raw.split(","):
        entry = item.strip()
        if not entry:
            continue
        caller, token = _parse_token_entry(entry)
        if caller in tokens:
            raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} defines caller {caller!r} more than once")
        if token in seen_tokens:
            raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} reuses the same token across multiple callers")
        tokens[caller] = token
        seen_tokens.add(token)


def caller_tokens() -> dict[str, str]:
    """Map of ``caller_id -> token`` from ``OPTICS_API_TOKENS`` and ``OPTICS_API_TOKEN``."""
    tokens: dict[str, str] = {}
    seen_tokens: set[str] = set()
    _add_named_tokens(os.environ.get(ENV_API_TOKENS, ""), tokens, seen_tokens)

    single = api_token()
    if single:
        # Solo OPTICS_API_TOKEN keeps caller "" for single-tenant backward compatibility;
        # alongside OPTICS_API_TOKENS it gets an isolated caller name.
        name = _DEFAULT_CALLER_NAME if tokens else ""
        if name in tokens or single in seen_tokens:
            raise OpticsError(Code.E0501, f"{ENV_API_TOKEN} conflicts with an entry in {ENV_API_TOKENS}")
        tokens[name] = single
    return tokens


def proxy_user_header() -> str:
    """Optional header name set by a trusted authenticating proxy, from ``OPTICS_PROXY_USER_HEADER``."""
    header = os.environ.get(ENV_PROXY_USER_HEADER, "").strip().lower()
    if header and any(ch.isspace() or ord(ch) < 32 or ch == ":" for ch in header):
        raise OpticsError(Code.E0501, f"{ENV_PROXY_USER_HEADER} has an invalid header name: {header!r}")
    return header


def trusted_proxies() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Trusted proxy IPs/CIDRs allowed to assert ``OPTICS_PROXY_USER_HEADER``, from ``OPTICS_TRUSTED_PROXIES``."""
    networks: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in os.environ.get(ENV_TRUSTED_PROXIES, "").split(","):
        entry = item.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError as exc:
            raise OpticsError(Code.E0501, f"{ENV_TRUSTED_PROXIES} has an invalid IP or CIDR: {entry!r}") from exc
    return tuple(networks)


def rate_limit_rpm() -> int:
    """Per-caller requests per minute limit from ``OPTICS_RATE_LIMIT_RPM``; 0 disables."""
    return positive_int_env(ENV_RATE_LIMIT_RPM)


def max_request_bytes() -> int:
    """Maximum request body size in bytes from ``OPTICS_MAX_REQUEST_BYTES``; 0 disables."""
    return positive_int_env(ENV_MAX_REQUEST_BYTES)


def validate_guard_config() -> None:
    """Validate all HTTP guard environment variables upfront; raises ``OpticsError(E0501)`` on invalid settings."""
    cors_origins()
    allowed_hosts()
    caller_tokens()
    header = proxy_user_header()
    proxies = trusted_proxies()
    _validate_proxy_auth_config(header, proxies)
    rate_limit_rpm()
    max_request_bytes()
    positive_int_env(ENV_MAX_SESSIONS_PER_CALLER)
    positive_int_env(ENV_SESSION_IDLE_S)


def _validate_proxy_auth_config(
    header: str, proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> None:
    if not header or proxies:
        return
    has_named = bool(os.environ.get(ENV_API_TOKENS, "").strip())
    if has_named or not api_token():
        raise OpticsError(
            Code.E0501,
            f"{ENV_PROXY_USER_HEADER} requires {ENV_TRUSTED_PROXIES} or {ENV_API_TOKEN} so callers cannot spoof identity headers",
        )


def auth_configured() -> bool:
    """Whether any caller authentication mechanism is configured."""
    return bool(api_token() or os.environ.get(ENV_API_TOKENS, "").strip() or proxy_user_header())


def _extract_credential(headers: Headers) -> str:
    auth = headers.get("authorization", "")
    if auth:
        scheme, _, given = auth.partition(" ")
        return given.strip() if scheme.lower() == "bearer" else ""
    return headers.get("x-api-key", "").strip()


def _match_caller_token(candidate: str, tokens: dict[str, str]) -> str | None:
    if not candidate or not tokens:
        return None
    candidate_bytes = candidate.encode("utf-8")
    matched: str | None = None
    for caller, expected in tokens.items():
        if hmac.compare_digest(candidate_bytes, expected.encode("utf-8")):
            matched = caller
    return matched


def _peer_in_networks(
    scope: Any, networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
) -> bool:
    client = scope.get("client")
    if not networks or not client:
        return False
    try:
        peer = ipaddress.ip_address(_hostname(str(client[0]).strip()))
    except ValueError:
        return False
    return any(peer in net for net in networks)


def _clean_proxy_user(raw: str) -> str:
    user = raw.strip()
    if not user or any(ord(ch) < 32 or ord(ch) == 127 for ch in user):
        return ""
    return user


class TokenGuard:
    """Authenticate requests via Bearer/API-key tokens or a trusted proxy header; health checks stay open.

    Reads environment configuration per request so tests and runtime overrides stay isolated; fails closed
    if authentication settings are malformed.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["path"] in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        try:
            allowed, caller = self._authenticate(scope)
        except OpticsError as exc:
            internal_logger.error("Invalid HTTP authentication configuration: %s", exc)
            await JSONResponse({"detail": "Server authentication configuration is invalid"}, status_code=500)(
                scope, receive, send
            )
            return
        if not allowed:
            await JSONResponse({"detail": "Not authenticated"}, status_code=401, headers=_AUTH_HEADERS)(
                scope, receive, send
            )
            return
        scope.setdefault("state", {})["caller_id"] = caller
        token = _CURRENT_CALLER.set(caller)
        try:
            await self.app(scope, receive, send)
        finally:
            _CURRENT_CALLER.reset(token)

    @staticmethod
    def _authenticate_proxy(
        scope: Any, headers: Headers, header_name: str, proxies: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...], matched_caller: str | None
    ) -> tuple[bool, str] | None:
        proxy_user = _clean_proxy_user(headers.get(header_name, ""))
        if proxies:
            return (True, proxy_user) if _peer_in_networks(scope, proxies) and proxy_user else None
        if matched_caller is None:
            return None
        return (True, proxy_user) if proxy_user else (False, "")

    @classmethod
    def _authenticate(cls, scope: Any) -> tuple[bool, str]:
        tokens = caller_tokens()
        header_name = proxy_user_header()
        proxies = trusted_proxies()
        _validate_proxy_auth_config(header_name, proxies)
        if not tokens and not header_name:
            return True, ""

        headers = Headers(scope=scope)
        matched_caller = _match_caller_token(_extract_credential(headers), tokens)

        if header_name:
            proxied = cls._authenticate_proxy(scope, headers, header_name, proxies, matched_caller)
            if proxied is not None:
                return proxied

        if matched_caller is not None:
            return True, matched_caller
        return False, ""


class RateLimitGuard:
    """Enforce a per-caller sliding-window rate limit (requests per minute) from ``OPTICS_RATE_LIMIT_RPM``."""

    def __init__(self, app: Any) -> None:
        self.app = app
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        try:
            limit = rate_limit_rpm()
        except OpticsError as exc:
            internal_logger.error("Invalid rate limit configuration: %s", exc)
            await JSONResponse({"detail": "Server rate limit configuration is invalid"}, status_code=500)(
                scope, receive, send
            )
            return
        if not limit:
            await self.app(scope, receive, send)
            return

        retry_after = self._check_limit(self._caller_key(scope), limit)
        if retry_after is not None:
            await JSONResponse(
                {"detail": "Rate limit exceeded"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )(scope, receive, send)
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _caller_key(scope: Any) -> str:
        caller = current_caller()
        if caller:
            return f"caller:{caller}"
        client = scope.get("client")
        host = str(client[0]) if client else "unknown"
        return f"ip:{host}"

    def _check_limit(self, key: str, limit: int) -> int | None:
        now = time.monotonic()
        cutoff = now - _RATE_WINDOW_S
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(bucket[0] + _RATE_WINDOW_S - now))
                return retry_after
            bucket.append(now)
            # Prune stale keys opportunistically so memory stays bounded across rotating callers/IPs.
            if len(self._hits) > 1024:
                stale = [k for k, q in self._hits.items() if k != key and (not q or q[-1] <= cutoff)]
                for k in stale:
                    del self._hits[k]
            return None


class RequestSizeGuard:
    """Reject HTTP request bodies larger than ``OPTICS_MAX_REQUEST_BYTES`` with 413."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = await self._read_limit(scope, receive, send)
        if not limit:
            if limit == 0:
                await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        content_length = headers.get("content-length")
        if not await self._check_content_length(content_length, limit, scope, receive, send):
            return

        if scope.get("method", "GET") in _BODY_METHODS or content_length is not None or "transfer-encoding" in headers:
            buffered = await self._read_bounded(receive, limit)
            if buffered is None:
                await self._too_large(scope, receive, send, limit)
                return
            receive = _replay_receive(buffered, receive)

        await self.app(scope, receive, send)

    @staticmethod
    async def _read_limit(scope: Any, receive: Any, send: Any) -> int | None:
        try:
            return max_request_bytes()
        except OpticsError as exc:
            internal_logger.error("Invalid request size configuration: %s", exc)
            await JSONResponse({"detail": "Server request size configuration is invalid"}, status_code=500)(
                scope, receive, send
            )
            return None

    async def _check_content_length(
        self, content_length: str | None, limit: int, scope: Any, receive: Any, send: Any
    ) -> bool:
        if content_length is None:
            return True
        try:
            declared = int(content_length)
        except ValueError:
            declared = -1
        if declared < 0:
            await JSONResponse({"detail": "Invalid Content-Length header"}, status_code=400)(scope, receive, send)
            return False
        if declared > limit:
            await self._too_large(scope, receive, send, limit)
            return False
        return True

    @staticmethod
    async def _too_large(scope: Any, receive: Any, send: Any, limit: int) -> None:
        await JSONResponse({"detail": f"Request body exceeds {limit} bytes"}, status_code=413)(scope, receive, send)

    @staticmethod
    async def _read_bounded(receive: Any, limit: int) -> list[dict[str, Any]] | None:
        chunks: list[dict[str, Any]] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                chunks.append(message)
                break
            body = message.get("body", b"")
            total += len(body)
            if total > limit:
                return None
            chunks.append(message)
            if not message.get("more_body", False):
                break
        return chunks


def _replay_receive(chunks: list[dict[str, Any]], original_receive: Any) -> Any:
    index = 0

    async def receive() -> dict[str, Any]:
        nonlocal index
        if index < len(chunks):
            item = chunks[index]
            index += 1
            return item
        return await original_receive()

    return receive


def add_http_guards(app: Any) -> None:
    """Add size limit, rate limit, caller auth, CORS allowlist and Host check to a Starlette/FastAPI app."""
    # Innermost first: HostGuard -> CORSMiddleware -> TokenGuard -> RateLimitGuard -> RequestSizeGuard -> routes.
    # Keeping guards inside CORS ensures preflights need no token and 401/413/429 responses carry CORS headers.
    app.add_middleware(RequestSizeGuard)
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
            "and browsers. Put it behind an authenticating gateway or a network policy.", server, host,
        )
