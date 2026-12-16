"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, bearer token, exposure warning."""
import hmac
import json
import ipaddress
import os
from contextlib import contextmanager
from contextvars import ContextVar
from fnmatch import fnmatchcase
from typing import Any, Iterator, Optional

from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, PlainTextResponse, Response

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.rate_limit import AuthThrottle, RateLimit, validate as validate_rate_limits
from optics_framework.common.utils import parse_json

ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
ENV_API_TOKENS = "OPTICS_API_TOKENS"  # nosec B105 - an env var name, not a secret
ENV_MAX_REQUEST_BODY_BYTES = "OPTICS_MAX_REQUEST_BODY_BYTES"
DEFAULT_MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
# probes and the builder page's own files carry no token
OPEN_PATHS = frozenset({"/", "/health", "/livez", "/readyz", "/builder", "/builder/builder.css", "/builder/builder.js"})
_CALLER: ContextVar[Optional[str]] = ContextVar("optics_caller", default=None)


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
    # Two labels after the wildcard, so '*.co.uk' still passes; that needs a public-suffix list.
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


def api_callers() -> dict[str, str]:
    """Caller name by token, from ``OPTICS_API_TOKENS`` (``name:token`` pairs, comma separated); none by default.

    One token for each caller of a shared server, so the server can tell callers apart and keep their sessions apart.
    """
    raw = os.environ.get(ENV_API_TOKENS, "").strip()
    if not raw:
        return {}
    if api_token():
        raise OpticsError(Code.E0501, f"Set {ENV_API_TOKEN} or {ENV_API_TOKENS}, not both: "
                                      f"give the shared token a name in {ENV_API_TOKENS} instead")
    callers: dict[str, str] = {}
    for number, entry in enumerate((e for e in raw.split(",") if e.strip()), 1):
        name, _, token = (part.strip() for part in entry.partition(":"))
        # The messages name the entry, never its token: they reach the server's log.
        if not name or not token:
            raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} entry {number} needs a name and a token, as name:token")
        if name in callers.values():
            raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} names the caller '{name}' twice")
        if token in callers:
            raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} gives '{callers[token]}' and '{name}' the same token")
        callers[token] = name
    if not callers:
        # Only separators, as an empty template expansion leaves: an empty map would turn the token check off.
        raise OpticsError(Code.E0501, f"{ENV_API_TOKENS} is set but names no caller; give it name:token pairs or unset it")
    return callers


def current_caller() -> Optional[str]:
    """The caller that ``OPTICS_API_TOKENS`` names for the request being served; None without named callers."""
    return _CALLER.get()


@contextmanager
def acting_as(caller: Optional[str]) -> Iterator[None]:
    """Run in process work for ``caller``, as when a server ends a session that another caller's request found idle."""
    reset = _CALLER.set(caller)
    try:
        yield
    finally:
        _CALLER.reset(reset)


class TokenGuard:
    """Refuse a request without a valid bearer token; the health checks stay open for probes.

    With ``OPTICS_API_TOKEN`` every caller shares one token. With ``OPTICS_API_TOKENS`` each caller has its own, and
    the guard names the caller for the rest of the request (``current_caller``). The tokens are read on each request,
    so the guard is always installed and does nothing while neither variable is set.
    """

    def __init__(self, app: Any, open_paths: frozenset[str] = OPEN_PATHS) -> None:
        self.app = app
        self.open_paths = open_paths

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["path"] in self.open_paths:
            await self.app(scope, receive, send)
            return
        try:
            callers = api_callers()
        except OpticsError as e:
            internal_logger.error("Refusing a request: %s", e)
            await JSONResponse({"detail": "The server's API tokens are misconfigured"}, status_code=500)(scope, receive, send)
            return
        shared = api_token()
        if not callers and not shared:
            await self.app(scope, receive, send)
            return
        scheme, _, given = Headers(scope=scope).get("authorization", "").partition(" ")
        sent = given.strip().encode() if scheme.lower() == "bearer" else None
        if callers:
            caller = self._caller(sent, callers)
            allowed = caller is not None
        else:
            caller = None
            allowed = sent is not None and hmac.compare_digest(sent, shared.encode())
        if not allowed:
            response = JSONResponse({"detail": "Not authenticated"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await response(scope, receive, send)
            return
        reset = _CALLER.set(caller)
        try:
            await self.app(scope, receive, send)
        finally:
            _CALLER.reset(reset)

    @staticmethod
    def _caller(sent: Optional[bytes], callers: dict[str, str]) -> Optional[str]:
        """The caller whose token was sent; every token is compared, so the time taken does not tell which matched."""
        found = None
        for token, name in callers.items():
            if sent is not None and hmac.compare_digest(sent, token.encode()):
                found = name
        return found


def max_request_body_bytes() -> int:
    """Maximum HTTP request body size in bytes, from ``OPTICS_MAX_REQUEST_BODY_BYTES`` (default 10 MiB)."""
    raw = os.environ.get(ENV_MAX_REQUEST_BODY_BYTES, "").strip()
    if not raw:
        return DEFAULT_MAX_REQUEST_BODY_BYTES
    if not (raw.isascii() and raw.isdigit()) or int(raw) < 1:
        raise OpticsError(Code.E0501, f"{ENV_MAX_REQUEST_BODY_BYTES} must be a whole number from 1 up, not {raw!r}")
    return int(raw)


class _BodyTooLarge(Exception):
    """Raised inside a wrapped ASGI receive callable once streamed bytes exceed the limit."""


def _too_large_response(limit: int) -> JSONResponse:
    return JSONResponse(
        {"detail": f"Request body exceeds the {limit}-byte limit ({ENV_MAX_REQUEST_BODY_BYTES})"},
        status_code=413,
    )


def _declared_length_exceeds(scope: Any, limit: int) -> bool:
    return any(
        val.strip().isascii() and val.strip().isdigit() and int(val.strip()) > limit
        for val in Headers(scope=scope).getlist("content-length")
    )


class BodySizeGuard:
    """Refuse HTTP request bodies larger than ``OPTICS_MAX_REQUEST_BODY_BYTES`` before reading or JSON parsing."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            limit = max_request_body_bytes()
        except OpticsError as e:
            internal_logger.error("Refusing a request: %s", e)
            await JSONResponse({"detail": "The server's request body limit is misconfigured"}, status_code=500)(
                scope, receive, send
            )
            return
        if _declared_length_exceeds(scope, limit):
            await _too_large_response(limit)(scope, receive, send)
            return
        await self._call_bounded(scope, receive, send, limit)

    async def _call_bounded(self, scope: Any, receive: Any, send: Any, limit: int) -> None:
        total = 0
        exceeded = False
        response_started = False

        async def limited_receive() -> dict[str, Any]:
            nonlocal total, exceeded
            message = await receive()
            if message.get("type") == "http.request":
                total += len(message.get("body", b""))
                if total > limit:
                    exceeded = True
                    raise _BodyTooLarge
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if exceeded:
                return
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _BodyTooLarge:
            # Handled below so a 413 is sent whether the app let _BodyTooLarge escape or swallowed it.
            exceeded = True
        if exceeded and not response_started:
            await _too_large_response(limit)(scope, receive, send)


def _repeated_key(body: bytes) -> Optional[OpticsError]:
    """The refusal of a JSON body that writes a key twice in one object; None for any other body, JSON or not."""
    try:
        # Decoded as json.loads decodes bytes, which is how FastAPI and MCP read the body: a BOM or UTF-16 body too.
        parse_json(body.decode(json.detect_encoding(body), "surrogatepass"), "The request body", code=Code.E0403)
    except OpticsError as error:
        return error
    except (ValueError, RecursionError):
        return None
    return None


class RepeatedKeyGuard:
    """Refuse a JSON request body that writes a key twice in one object, which FastAPI and MCP would read as its last.

    Runs inside ``BodySizeGuard``, so the body it reads whole is bounded. A body that is not JSON goes on to the app,
    which answers it as before, and so does a request to an open path, which reads no body and needs no token.
    """

    def __init__(self, app: Any, open_paths: frozenset[str] = OPEN_PATHS) -> None:
        self.app = app
        self.open_paths = open_paths

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        content_type = Headers(scope=scope).get("content-type", "") if scope["type"] == "http" else ""
        json_body = content_type.split(";")[0].strip().lower().endswith(("/json", "+json"))
        if not json_body or scope["path"] in self.open_paths:
            await self.app(scope, receive, send)
            return
        messages = []
        while True:
            message = await receive()
            messages.append(message)
            if message.get("type") != "http.request" or not message.get("more_body"):
                break
        error = _repeated_key(b"".join(m.get("body", b"") for m in messages))
        if error:
            # ASCII-escaped: the repeated key can hold a lone surrogate, which UTF-8 cannot encode.
            refusal = json.dumps({"detail": error.to_payload(include_status=True)})
            await Response(refusal, status_code=error.status_code, media_type="application/json")(scope, receive, send)
            return

        async def replay() -> dict[str, Any]:
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)


class CorsGuard:
    """The ``OPTICS_CORS_ORIGINS`` allowlist, read at the app's first request, after its lifespan has checked it.

    Starlette builds the middleware on the app's first call, the lifespan's. Reading the variable then would raise
    before the lifespan runs, and uvicorn takes that for an app without a lifespan and serves on.
    """

    def __init__(self, app: Any, expose_headers: tuple[str, ...] = ()) -> None:
        self.app = app
        self.expose_headers = expose_headers
        self.cors: Any = None

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if self.cors is None:
            origins = cors_origins()
            self.cors = CORSMiddleware(
                self.app, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"],
                expose_headers=["Retry-After", *self.expose_headers],  # the 429 and 503 the guards send
            ) if origins else self.app
        await self.cors(scope, receive, send)


def check_http_guards() -> None:
    """Refuse a bad guard variable, so a server stops at startup, not at its first request."""
    allowed_hosts()
    api_callers()
    max_request_body_bytes()
    validate_rate_limits()
    cors_origins()


def http_guards(open_paths: frozenset[str] = OPEN_PATHS, expose_headers: tuple[str, ...] = ()) -> list[Middleware]:
    """The Host check, the CORS allowlist, the bearer token, the rate limits, the body size limit and the repeated-key
    check, outermost first.

    Building the list reads no variable: other commands import the app of ``optics serve``. The guards read them when
    the app runs, and a server calls ``check_http_guards`` as it starts.
    """
    # The guards run inside CORS so preflight stays open and 401/413/429 keep CORS headers. The sign-in throttle reads
    # the token guard's 401 from outside it; the request limit runs inside it, where the caller is named.
    return [
        Middleware(HostGuard),
        Middleware(CorsGuard, expose_headers=expose_headers),
        Middleware(AuthThrottle, open_paths=open_paths),
        Middleware(TokenGuard, open_paths=open_paths),
        Middleware(RateLimit, caller=current_caller, open_paths=open_paths),
        Middleware(BodySizeGuard),
        Middleware(RepeatedKeyGuard, open_paths=open_paths),
    ]


def add_http_guards(app: Any) -> None:
    """Add ``http_guards`` to an app built before them, such as the FastAPI app of ``optics serve``."""
    for guard in reversed(http_guards()):  # the last one added runs outermost
        app.add_middleware(guard.cls, *guard.args, **guard.kwargs)


def warn_if_exposed(server: str, host: str) -> None:
    """Warn that a server bound beyond loopback has no authentication, or sends its token over plain HTTP."""
    if is_loopback(host):
        return
    if api_token() or api_callers():
        internal_logger.warning(
            "%s listens on %s over plain HTTP, so the API token travels in clear text. Reach it through TLS "
            "(a reverse proxy) or an encrypted tunnel.", server, host,
        )
        return
    internal_logger.warning(
        "%s listens on %s with no authentication: anyone who can reach it can drive its devices "
        "and browsers. Put it behind an authenticating gateway or a network policy.", server, host,
    )
