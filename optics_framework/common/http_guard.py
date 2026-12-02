"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, API keys, exposure warning."""
import hashlib
import hmac
import ipaddress
import os
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from optics_framework.common.config_handler import load_project_yaml
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
ENV_API_KEYS_FILE = "OPTICS_API_KEYS_FILE"
DEFAULT_CALLER = "default"
OPEN_PATHS = frozenset({"/", "/health"})
_CALLER = "caller"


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


class _Caller(BaseModel):
    """One ``callers`` entry. An unknown field is refused, not ignored, so a misspelt setting never looks applied."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    key_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")


class _KeysFile(BaseModel):
    """The keys file: a ``callers`` list with at least one entry and nothing beside it."""

    model_config = ConfigDict(extra="forbid")

    callers: list[_Caller] = Field(min_length=1)


def _sha256(key: str) -> str:
    """The form a key is compared in. Keys are random, so plain SHA-256 is enough and keeps each request's check cheap."""
    return hashlib.sha256(key.encode()).hexdigest()


@lru_cache
def _keys_file(path: str) -> Mapping[str, str]:
    """Caller names by key hash from ``OPTICS_API_KEYS_FILE``; read once, so changing a key needs a restart."""
    try:
        listed = _KeysFile.model_validate(load_project_yaml(path, unique_keys=True))
    except (OSError, yaml.YAMLError) as e:
        raise OpticsError(Code.E0501, f"{ENV_API_KEYS_FILE}: {path} cannot be used", cause=e) from e
    except ValidationError as e:
        # Where and what only, never the value: a raw key written in place of its hash would reach the log.
        problems = "; ".join(f"{'.'.join(map(str, error['loc']))}: {error['msg']}" for error in e.errors())
        raise OpticsError(Code.E0501, f"{ENV_API_KEYS_FILE}: {path} is not a list of callers ({problems})") from None
    # A name owns sessions, so it is listed once, and a key must name one caller. sha256("") is what
    # `printf %s "$KEY" | sha256sum` writes when KEY is unset, and it would let in an empty bearer key.
    names: dict[str, str] = {}
    for caller in listed.callers:
        key_sha256 = caller.key_sha256.lower()
        if caller.name in names.values():
            raise OpticsError(Code.E0501, f"{ENV_API_KEYS_FILE}: {path} lists {caller.name!r} twice")
        if key_sha256 in names:
            raise OpticsError(Code.E0501, f"{ENV_API_KEYS_FILE}: {path} gives {names[key_sha256]!r} and {caller.name!r} the same key")
        if key_sha256 == _sha256(""):
            raise OpticsError(Code.E0501, f"{ENV_API_KEYS_FILE}: {path} gives {caller.name!r} the hash of an empty key")
        names[key_sha256] = caller.name
    return names


def callers() -> Mapping[str, str]:
    """Caller names by the sha256 of their bearer key: from ``OPTICS_API_KEYS_FILE``, else ``OPTICS_API_TOKEN`` as one
    caller named ``default``; empty, so no key is asked for, while neither is set."""
    path = os.environ.get(ENV_API_KEYS_FILE, "").strip()
    token = api_token()
    if path and token:
        raise OpticsError(Code.E0501, f"Set {ENV_API_KEYS_FILE} or {ENV_API_TOKEN}, not both; list the token's holders in the keys file")
    if path:
        return _keys_file(path)
    return {_sha256(token): DEFAULT_CALLER} if token else {}


def request_caller(request: Request) -> str:
    """The caller ``TokenGuard`` named for this request; "" while the server asks for no key."""
    return request.scope.get("state", {}).get(_CALLER, "")


class TokenGuard:
    """Name each request's caller by its bearer key and refuse a key that names no caller; the health check stays open.

    The keys are read on each request, so the guard is always installed and names every caller "" while none is set.
    ``OPTICS_API_TOKEN`` is compared by its hash too, so both settings take the same path.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            caller = self._caller(scope)
            if caller is None:
                response = JSONResponse({"detail": "Not authenticated"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
                await response(scope, receive, send)
                return
            scope.setdefault("state", {})[_CALLER] = caller
        await self.app(scope, receive, send)

    @staticmethod
    def _caller(scope: Any) -> str | None:
        """The caller the request's bearer key names; "" when no key is needed, None when its key names no caller."""
        keys = callers()
        if not keys or scope["path"] in OPEN_PATHS:
            return ""
        scheme, _, given = Headers(scope=scope).get("authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return None
        digest = _sha256(given.strip())
        # Compared with every hash in constant time rather than looked up, so a request's timing says nothing of the keys.
        named = [name for key_sha256, name in keys.items() if hmac.compare_digest(digest, key_sha256)]
        return named[0] if named else None


def add_http_guards(app: Any) -> None:
    """Add the API keys, the CORS allowlist and the Host check to a Starlette/FastAPI app."""
    callers()  # A keys setting the server cannot use stops it here, at start, instead of failing every request.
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
