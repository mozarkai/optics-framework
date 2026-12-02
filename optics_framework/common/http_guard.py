"""HTTP guards for the servers that expose keywords: CORS allowlist, Host check, bearer token, exposure warning.

``OPTICS_API_TOKEN`` is one shared caller. ``OPTICS_API_KEYS`` and ``OPTICS_API_KEYS_FILE`` name
distinct callers and are stored only as ``sha256:<hex>`` digests (optional ``:<unix expiry>``).
``OPTICS_SHARED=1`` refuses to serve without one of those credentials. Rate limits and the
per-caller session cap live in this process: with several workers each process counts alone.
"""
import hashlib
import hmac
import ipaddress
import math
import os
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse, PlainTextResponse

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger, register_config_secret

ENV_CORS_ORIGINS = "OPTICS_CORS_ORIGINS"
ENV_ALLOWED_HOSTS = "OPTICS_ALLOWED_HOSTS"
ENV_API_TOKEN = "OPTICS_API_TOKEN"  # nosec B105 - an env var name, not a secret
ENV_API_KEYS = "OPTICS_API_KEYS"  # nosec B105 - an env var name, not a secret
ENV_API_KEYS_FILE = "OPTICS_API_KEYS_FILE"  # nosec B105 - an env var name, not a secret
ENV_SHARED = "OPTICS_SHARED"
ENV_RATE_LIMIT = "OPTICS_RATE_LIMIT"
ENV_RATE_WINDOW = "OPTICS_RATE_WINDOW_S"
ENV_AUTH_RATE_LIMIT = "OPTICS_AUTH_RATE_LIMIT"
ENV_MAX_SESSIONS = "OPTICS_MAX_SESSIONS_PER_CALLER"
OPEN_PATHS = frozenset({"/", "/health"})
SHARED_ID = "shared"
_ON = frozenset({"1", "true", "yes", "on"})
_ENTRY = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]{0,63}):sha256:(?P<digest>[0-9a-f]{64})(?::(?P<exp>\d{1,12}))?$"
)
_SHA = re.compile(r"[0-9a-f]{64}")
_MAX_KEY_FILE = 64 * 1024
_MAX_LIMIT = 100_000
_MAX_BUCKETS = 4096
_NOT_AUTHENTICATED = "Not authenticated"
_TOO_MANY = "Too many requests"
_DUMMY = hashlib.sha256(b"optics-auth-dummy").digest()
_Count = Callable[[str], int]
_Revoke = Callable[[set[str], bool], None]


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


def new_token() -> str:
    """A fresh high-entropy bearer token. Give it to one person; configure only :func:`hash_token` of it."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """``sha256:<hex>`` for ``OPTICS_API_KEYS``. The token itself is what the client sends."""
    if not isinstance(token, str) or len(token) < 16 or token.strip() != token:
        raise ValueError("A token must be at least 16 characters and have no surrounding whitespace")
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def shared_mode() -> bool:
    """True when ``OPTICS_SHARED`` is on. The server then requires a credential."""
    return os.environ.get(ENV_SHARED, "").strip().lower() in _ON


def auth_required() -> bool:
    """True when a request must carry a bearer token."""
    if shared_mode():
        return True
    material = _load()
    return material.declared or material.invalid


def _has_usable_credential(material) -> bool:
    """A shared token, or at least one named key that has not expired. Invalid configuration is not usable."""
    if material.invalid:
        return False
    if material.shared_digest is not None:
        return True
    return any(not _expired(key) for key in material.keys)


def ensure_shared_configured() -> None:
    """Stop ``optics serve`` before it listens when shared mode has no usable credential.

    A declared file or variable is not enough: the file must be readable, the entries valid, and at
    least one credential unexpired. Rotation after this check still happens on each request.
    """
    if shared_mode() and not _has_usable_credential(_load()):
        raise OpticsError(
            Code.E0501,
            "OPTICS_SHARED is set but no usable API credential is configured.",
            hint="Set OPTICS_API_TOKEN, or OPTICS_API_KEYS / OPTICS_API_KEYS_FILE with at least one unexpired "
            "name:sha256:<hex> entry from hash_token(). A missing file, an invalid entry, or only expired keys "
            "does not count. Generate a token with new_token().",
        )


def current_caller() -> str | None:
    """The caller the guard admitted for this request; None when authentication is off."""
    return _caller.get()


def named_keys_active() -> bool:
    """True when at least one unexpired named caller is configured."""
    material = _load()
    return not material.invalid and any(not _expired(key) for key in material.keys)


def caller_may_access(owner: str | None) -> bool:
    """Whether the admitted caller may use a session owned by ``owner``.

    One shared token is a single operator, so a session created outside HTTP stays usable.
    Named keys never share those sessions.
    """
    if not auth_required():
        return True
    caller = current_caller()
    if caller is None:
        return False
    if owner == caller:
        return True
    return owner is None and not named_keys_active()


def configure_sessions(count: _Count, on_revoked: _Revoke) -> None:
    """Register how many sessions a caller holds, and how to end sessions when a caller loses access.

    Neither callback may call back into this module.
    """
    global _count_sessions, _on_revoked
    _count_sessions = count
    _on_revoked = on_revoked


def reserve_session(caller: str | None) -> bool:
    """Hold a session slot for ``caller``. False when that caller is at the cap. A cap of 0 is unlimited."""
    cap = _limit(ENV_MAX_SESSIONS, 8 if shared_mode() else 0)
    if cap <= 0 or not caller:
        return True
    with _lock:
        try:
            active = _count_sessions(caller)
        except Exception:
            internal_logger.warning("Could not count sessions while reserving a slot")
            return False
        pending = _pending.get(caller, 0)
        closing = _closing.get(caller, 0)
        if active + pending + closing >= cap:
            return False
        _pending[caller] = pending + 1
        return True


def release_reservation(caller: str | None) -> None:
    """Drop a slot reserved by :func:`reserve_session` once the session is stored or the start has failed."""
    if not caller:
        return
    with _lock:
        _release_count(_pending, caller)


def _release_count(counts: dict[str, int], caller: str) -> None:
    left = counts.get(caller, 0) - 1
    if left > 0:
        counts[caller] = left
    else:
        counts.pop(caller, None)


def _consume_pending_locked(caller: str | None) -> bool:
    """Turn one pending slot into a registered session. The caller holds ``_lock``."""
    if not caller or _pending.get(caller, 0) <= 0:
        return False
    _release_count(_pending, caller)
    return True


def _restore_pending_locked(caller: str | None) -> None:
    """The caller holds ``_lock``. A publication that did not keep the session returns its slot."""
    if caller:
        _pending[caller] = _pending.get(caller, 0) + 1


def _place_session(caller: str | None, insert: Callable[[], Any]) -> None:
    """Insert the session and consume its pending slot as one account."""
    with _lock:
        placed = insert()
        if placed is not None and _consume_pending_locked(caller):
            placed.reservation_transferred = True


def _withdraw_session(caller: str | None, retract: Callable[[], Any]) -> None:
    """Drop an insert that did not stay published, and return its slot unless another closer took it."""
    with _lock:
        removed = retract()
        if removed is None or not getattr(removed, "reservation_transferred", False):
            return
        removed.reservation_transferred = False
        _restore_pending_locked(caller)


def take_registered(pop: Callable[[], Any]) -> Any:
    """Pop a session and, when its slot already left pending, count it as closing until its driver stops."""
    with _lock:
        session = pop()
        if session is None:
            return None
        _closing_sessions[session.session_id] = session
        if getattr(session, "reservation_transferred", False) and session.caller_id:
            _closing[session.caller_id] = _closing.get(session.caller_id, 0) + 1
        return session


def closing_session(session_id: str) -> Any:
    """The session whose driver is stopping, so another closer can wait for that one stop."""
    with _lock:
        return _closing_sessions.get(session_id)


def finish_closing(session: Any) -> None:
    """The driver stop finished. The slot it held while closing is free."""
    with _lock:
        _closing_sessions.pop(getattr(session, "session_id", None), None)
        if getattr(session, "reservation_transferred", False) and getattr(session, "caller_id", None):
            _release_count(_closing, session.caller_id)


def set_publication_hooks(
    *, before: Callable[[], None] | None = None, after: Callable[[], None] | None = None,
) -> None:
    """Run inside the publication lock, before the access check and after the insert. Tests use this."""
    global _before_publish_check, _after_publish_insert
    _before_publish_check = before
    _after_publish_insert = after


def reset_for_tests() -> None:
    """Clear process-local credentials, limits and revocation memory."""
    global _cache_key, _material, _previous, _material_generation, _applied_generation, _applied_material
    _cache_key = None
    _material = _EMPTY
    _previous = None
    _material_generation = 0
    _applied_generation = -1
    _applied_material = _EMPTY
    set_publication_hooks()
    _logged.clear()
    with _lock:
        _requests.clear()
        _failures.clear()
        _pending.clear()
        _closing.clear()
        _closing_sessions.clear()


class TokenGuard:
    """Require a bearer token when credentials or shared mode are configured.

    ``/`` and ``/health`` stay open so probes keep working. The credential set is read on each
    request. Named callers are identified by the hash of the token, and a failed attempt is
    counted per client address so one address cannot spend another caller's request quota.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path") in OPEN_PATHS:
            _refresh()
            await self.app(scope, receive, send)
            return
        decision = _admit(scope)
        if decision.status:
            await _reject(decision)(scope, receive, send)
            return
        token = _caller.set(decision.caller)
        try:
            await self.app(scope, receive, send)
        finally:
            _caller.reset(token)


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


@dataclass(frozen=True)
class _Key:
    name: str
    digest: bytes
    expires_at: int | None


@dataclass(frozen=True)
class _Material:
    shared_digest: bytes | None
    keys: tuple[_Key, ...]
    invalid: bool
    declared: bool


@dataclass(frozen=True)
class _Decision:
    status: int | None = None
    caller: str | None = None
    retry_after: int | None = None
    detail: str = ""


_EMPTY = _Material(None, (), False, False)
_caller: ContextVar[str | None] = ContextVar("optics_http_caller", default=None)
_lock = threading.Lock()
_requests: dict[str, deque[float]] = {}
_failures: dict[str, deque[float]] = {}
_pending: dict[str, int] = {}
_closing: dict[str, int] = {}
_closing_sessions: dict[str, Any] = {}
_logged: set[str] = set()
_cache_key: tuple | None = None
_material = _EMPTY
_material_generation = 0
_applied_generation = -1
_applied_material = _EMPTY
_previous: set[str] | None = None
_load_lock = threading.Lock()
_publish_lock = threading.Lock()
_before_publish_check: Callable[[], None] | None = None
_after_publish_insert: Callable[[], None] | None = None


def _no_sessions(_caller_id: str) -> int:
    return 0


def _no_revoke(_callers: set[str], _drop_unowned: bool) -> None:
    return None


_count_sessions: _Count = _no_sessions
_on_revoked: _Revoke = _no_revoke


def _expired(key: _Key) -> bool:
    return key.expires_at is not None and key.expires_at <= time.time()


def _digest(value: str) -> bytes:
    try:
        raw = value.encode("utf-8")
    except UnicodeError:
        raw = b""
    return hashlib.sha256(raw).digest()


def _log_once(message: str) -> None:
    if message in _logged:
        return
    _logged.add(message)
    internal_logger.error("%s", message)


def _limit(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        _log_once(f"{name} is not an integer")
        return default
    if value < 0 or value > _MAX_LIMIT:
        _log_once(f"{name} is out of range")
        return default
    return value


def _window() -> float:
    value = _limit(ENV_RATE_WINDOW, 60)
    if value <= 0:
        return 60.0
    return float(min(value, 86_400))


def _request_limit() -> int:
    return _limit(ENV_RATE_LIMIT, 300 if shared_mode() else 0)


def _names(material: _Material) -> set[str]:
    if material.invalid:
        return set()
    names = {key.name for key in material.keys if not _expired(key)}
    if material.shared_digest is not None:
        names.add(SHARED_ID)
    return names


def _drops_unowned(material: _Material) -> bool:
    return not material.invalid and any(not _expired(key) for key in material.keys)


def _note_callers(material: _Material) -> tuple[set[str], bool]:
    """Remember who may hold a session. Returns callers who lost access, and whether unowned sessions end."""
    global _previous
    names = _names(material)
    gone = set() if _previous is None else _previous - names
    drop = _drops_unowned(material)
    _previous = set(names)
    return gone, drop


def _caller_current(caller: str | None, material: _Material) -> bool:
    """Whether a session for ``caller`` may be published now.

    ``None`` is an in-process start with no HTTP identity. It stays unowned; it is not a grant to
    use someone else's session.
    """
    if caller is None:
        return True
    if material.invalid:
        return False
    return caller in _names(material)


def _adopt(material: _Material, generation: int) -> tuple[set[str], bool, _Material]:
    """Apply a credential snapshot when it is newer than the one already recorded.

    The caller holds ``_publish_lock``. An older snapshot must not put a removed name back.
    """
    global _applied_generation, _applied_material
    if generation < _applied_generation:
        return set(), False, _applied_material
    if generation == _applied_generation:
        # The file did not change, but a key in it may have passed its expiry.
        gone, drop = _note_callers(_applied_material)
        return gone, drop, _applied_material
    gone, drop = _note_callers(material)
    _applied_generation = generation
    _applied_material = material
    return gone, drop, material


def _handoff(gone: set[str], drop: bool) -> None:
    """End sessions for callers who lost access. Never call this while holding ``_publish_lock``."""
    if gone or drop:
        _on_revoked(gone, drop)


def publish_session(caller: str | None, insert: Callable[[], Any], retract: Callable[[], Any]) -> bool:
    """Insert ``caller``'s session only while that caller is still authorized. False: do not keep it.

    The check and the insert share the lock with the credential record, so a key removed before
    insert cannot be forgotten. The removal is handed to revocation after the lock is released.
    A same-name hash change keeps the caller. The key file is read outside the lock. ``retract``
    runs only when the caller was removed after the insert.
    """
    with _publish_lock:
        if _before_publish_check is not None:
            _before_publish_check()
    material, generation = _read_material()
    with _publish_lock:
        gone, _drop, current = _adopt(material, generation)
        if not _caller_current(caller, current):
            allowed = False
        else:
            _place_session(caller, insert)
            if _after_publish_insert is not None:
                _after_publish_insert()
            allowed = True
    _handoff(gone, False)
    if not allowed:
        return False
    material, generation = _read_material()
    with _publish_lock:
        gone, _drop, current = _adopt(material, generation)
        kept = _caller_current(caller, current)
        if not kept:
            _withdraw_session(caller, retract)
    _handoff(gone, False)
    return kept


def _sync(material: _Material, generation: int) -> _Material:
    """Record a snapshot and revoke outside the lock. A named-key server still drops unowned sessions."""
    with _publish_lock:
        gone, drop, current = _adopt(material, generation)
        if not drop:
            drop = _drops_unowned(current)
    _handoff(gone, drop)
    return current


def _read_key_file(path: str) -> tuple[str, str | None]:
    if not path:
        return "", None
    try:
        with open(path, encoding="utf-8") as handle:
            body = handle.read(_MAX_KEY_FILE + 1)
    except (OSError, UnicodeError):
        return "", "OPTICS_API_KEYS_FILE cannot be read"
    if len(body) > _MAX_KEY_FILE:
        return "", "OPTICS_API_KEYS_FILE is larger than 64 KiB"
    return body, None


def _parse_shared(token: str) -> tuple[bytes | None, str | None]:
    if not token:
        return None, None
    if token.startswith("sha256:"):
        hexpart = token[7:]
        if _SHA.fullmatch(hexpart):
            return bytes.fromhex(hexpart), None
        return None, "OPTICS_API_TOKEN hash is not sha256:<64 hex>"
    # The env value stays with the operator; the redactor needs it so a log cannot echo it.
    register_config_secret("api_token", token)
    return _digest(token), None


def _pieces(text: str, sep: str) -> list[str]:
    if not text:
        return []
    return [part.strip() for part in text.split(sep)]


def _add_entry(chunk: str, found: list[_Key], names: set[str], digests: set[bytes]) -> str | None:
    if not chunk or chunk.startswith("#"):
        return None
    match = _ENTRY.fullmatch(chunk)
    reserved = match is None or match.group("name") == SHARED_ID or match.group("name").startswith("_")
    if reserved:
        return "An API key entry is not name:sha256:<64 hex>[:<unix expiry>]"
    name = match.group("name")
    digest = bytes.fromhex(match.group("digest"))
    if name in names or digest in digests:
        return "Two API keys share a name or a credential"
    names.add(name)
    digests.add(digest)
    expiry = match.group("exp")
    found.append(_Key(name, digest, int(expiry) if expiry else None))
    return None


def _parse_entries(raw: str, file_text: str) -> tuple[tuple[_Key, ...], str | None]:
    found: list[_Key] = []
    names: set[str] = set()
    digests: set[bytes] = set()
    for chunk in _pieces(raw, ",") + _pieces(file_text, "\n"):
        error = _add_entry(chunk, found, names, digests)
        if error:
            return (), error
    return tuple(found), None


def _assemble(token: str, raw: str, path: str, file_text: str, file_error: str | None) -> _Material:
    shared, token_error = _parse_shared(token)
    keys, parse_error = _parse_entries(raw, file_text)
    error = token_error or file_error or parse_error
    if error is None and (raw or path) and not keys:
        error = "API key configuration contains no callers"
    if error is None and shared is not None and any(item.digest == shared for item in keys):
        error = "OPTICS_API_TOKEN matches a named caller credential"
    if error:
        _log_once(error)
        return _Material(None, (), True, True)
    return _Material(shared, keys, False, bool(token or raw or path))


def _read_material() -> tuple[_Material, int]:
    """The current credentials and the generation of that snapshot. The file is not read under the publish lock."""
    global _cache_key, _material, _material_generation
    with _load_lock:
        token = os.environ.get(ENV_API_TOKEN, "").strip()
        raw = os.environ.get(ENV_API_KEYS, "").strip()
        path = os.environ.get(ENV_API_KEYS_FILE, "").strip()
        file_text, file_error = _read_key_file(path)
        key = (_digest(token), _digest(raw), path, _digest(file_text), file_error)
        if key != _cache_key:
            _material = _assemble(token, raw, path, file_text, file_error)
            _cache_key = key
            _material_generation += 1
        return _material, _material_generation


def _load() -> _Material:
    material, _generation = _read_material()
    return material


def _refresh() -> _Material:
    material, generation = _read_material()
    return _sync(material, generation)


def _match(digest: bytes, keys: tuple[_Key, ...]) -> str | None:
    found = None
    for key in keys:
        if _expired(key):
            continue
        if hmac.compare_digest(digest, key.digest):
            found = key.name
    return found


def _identify(presented: str, material: _Material) -> str | None:
    if not presented:
        hmac.compare_digest(_DUMMY, _digest("optics-auth-empty"))
        return None
    digest = _digest(presented)
    if material.invalid:
        hmac.compare_digest(digest, _DUMMY)
        return None
    found = _match(digest, material.keys)
    if found:
        return found
    if material.shared_digest is not None and hmac.compare_digest(digest, material.shared_digest):
        return SHARED_ID
    return None


def _presented(scope: Any) -> str:
    scheme, _, given = Headers(scope=scope).get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return given.strip()


def _client_ip(scope: Any) -> str:
    client = scope.get("client")
    if isinstance(client, tuple) and client and client[0]:
        return str(client[0])
    return "unknown"


def _trim(bucket: deque[float], now: float, window: float) -> None:
    while bucket and now - bucket[0] >= window:
        bucket.popleft()


def _retry_after(bucket: deque[float], now: float, window: float) -> int:
    return max(1, math.ceil(window - (now - bucket[0])))


def _stored(store: dict[str, deque[float]], key: str) -> deque[float]:
    if key not in store and len(store) >= _MAX_BUCKETS:
        store.pop(next(iter(store)), None)
    return store.setdefault(key, deque())


def _peek(store: dict[str, deque[float]], key: str, limit: int, now: float, window: float) -> int | None:
    if limit <= 0:
        return None
    with _lock:
        bucket = store.get(key)
        if not bucket:
            return None
        _trim(bucket, now, window)
        if len(bucket) >= limit:
            return _retry_after(bucket, now, window)
        if not bucket:
            store.pop(key, None)
        return None


def _hit(store: dict[str, deque[float]], key: str, limit: int, now: float, window: float) -> int | None:
    if limit <= 0:
        return None
    with _lock:
        bucket = _stored(store, key)
        _trim(bucket, now, window)
        if len(bucket) >= limit:
            return _retry_after(bucket, now, window)
        bucket.append(now)
        return None


def _anonymous(scope: Any) -> _Decision:
    retry = _hit(_requests, "ip:" + _client_ip(scope), _request_limit(), time.monotonic(), _window())
    if retry:
        return _Decision(429, retry_after=retry, detail=_TOO_MANY)
    return _Decision()


def _authenticated(scope: Any, material: _Material) -> _Decision:
    ip = _client_ip(scope)
    now = time.monotonic()
    window = _window()
    auth_limit = _limit(ENV_AUTH_RATE_LIMIT, 30)
    blocked = _peek(_failures, ip, auth_limit, now, window)
    if blocked:
        return _Decision(429, retry_after=blocked, detail=_TOO_MANY)
    caller = _identify(_presented(scope), material)
    if caller is None:
        return _rejected(ip, auth_limit, now, window)
    retry = _hit(_requests, "id:" + caller, _request_limit(), now, window)
    if retry:
        return _Decision(429, retry_after=retry, detail=_TOO_MANY)
    return _Decision(caller=caller)


def _rejected(ip: str, auth_limit: int, now: float, window: float) -> _Decision:
    retry = _hit(_failures, ip, auth_limit, now, window)
    if retry:
        return _Decision(429, retry_after=retry, detail=_TOO_MANY)
    return _Decision(401, detail=_NOT_AUTHENTICATED)


def _admit(scope: Any) -> _Decision:
    material = _refresh()
    if shared_mode() and not material.declared:
        _log_once("OPTICS_SHARED is set but no API credential is configured")
    if shared_mode() or material.declared or material.invalid:
        return _authenticated(scope, material)
    return _anonymous(scope)


def _reject(decision: _Decision) -> JSONResponse:
    headers: dict[str, str] = {}
    if decision.status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    if decision.retry_after:
        headers["Retry-After"] = str(decision.retry_after)
    return JSONResponse({"detail": decision.detail}, status_code=decision.status or 401, headers=headers)
