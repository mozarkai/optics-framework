import asyncio
import base64
import contextlib
import hashlib
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from optics_framework.common.Junit_eventhandler import cleanup_junit, setup_junit
from optics_framework.common.config_handler import Config, ConfigHandler, config_from
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.image_decode import image_size
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import internal_logger, register_marked_secret
from optics_framework.common.models import (
    ApiData,
    DriverBinding,
    ElementData,
    ErrorDefinitions,
    ModuleData,
    SessionState,
    SessionStatus,
    TemplateData,
    TestCaseNode,
)
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.utils import register_secret

DEFAULT_LEASE_TTL_S = 300.0
MAX_INLINE_TEMPLATE_BYTES = 10 * 1024 * 1024
ENV_SESSION_STORE = "OPTICS_SESSION_STORE"
_SAFE_TEMPLATE_RE = re.compile(r"[^a-zA-Z0-9_.-]")
_DEVICE_ID_KEYS = ("appium:udid", "udid", "appium:deviceName", "deviceName", "serial")
_SESSION_NOT_FOUND = "Session not found"


class SessionConflictError(OpticsError):
    """Session operation refused because of current ownership, busy state or sticky driver."""

    def __init__(self, code: str | Code, message: str, **kwargs: Any) -> None:
        super().__init__(code, message=message, **kwargs)
        self.status_code = 409


class SessionOwnedElsewhere(SessionConflictError):
    """Another active worker holds a valid lease for the requested session."""

    def __init__(self, session_id: str, owner_instance_id: Optional[str] = None) -> None:
        owner = f" by instance '{owner_instance_id}'" if owner_instance_id else ""
        super().__init__(
            Code.E0702,
            message=f"Session '{session_id}' is currently leased{owner}.",
        )


def safe_template_filename(name: str) -> str:
    """Return a validated single-segment stem for a session template file."""
    if "/" in name or "\\" in name or ".." in name:
        raise ValueError("Template name must not contain path segments (/, \\, ..)")
    stem = _SAFE_TEMPLATE_RE.sub("_", name).strip("._")
    if not stem or stem in (".", ".."):
        raise ValueError("Template name is invalid or reserved")
    if len(stem) > 200:
        raise ValueError("Template name is too long")
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    return f"{stem}-{digest}"


def _to_dict_list(configs: list) -> list:
    """Convert list of config item dicts to dicts, using model_dump() where available."""
    result = []
    for item in configs:
        new_item = {}
        for name, details in item.items():
            new_item[name] = details.model_dump() if hasattr(details, "model_dump") else details
        result.append(new_item)
    return result


def _get_enabled_config_list(config: object, attr_name: str) -> list:
    """Return enabled config items for the given attribute as a list of dicts."""
    all_configs = getattr(config, attr_name, [])
    enabled = [
        item for item in all_configs
        for _name, details in item.items()
        if details.enabled
    ]
    return _to_dict_list(enabled)


def _maybe_setup_junit(
    config: Config, session_id: str, execution_output_path: Optional[str]
) -> None:
    """Configure json_path when json_log is enabled and enable JUnit event logging for the session."""
    if execution_output_path is None:
        return
    if config.json_log is True:
        config.json_path = (
            str(Path(config.json_path).expanduser())
            if config.json_path
            else str((Path(execution_output_path) / "logs.json").expanduser())
        )
    setup_junit(session_id, config)


def _release(session_id: str, session_dir: Optional[str]) -> None:
    """Drop what a session holds outside itself: its JUnit handler, its temp folder and its event manager."""
    cleanup_junit(session_id)
    if session_dir:
        try:
            shutil.rmtree(session_dir)
        except OSError as e:
            internal_logger.warning("Failed to remove session directory %s: %s", session_dir, e)
    get_event_manager_registry().remove_session(session_id)


def _extract_device_id(capabilities: Dict[str, Any]) -> Optional[str]:
    for key in _DEVICE_ID_KEYS:
        value = capabilities.get(key)
        if value:
            return str(value)
    return None


def _dump_enabled_entry(details: Any) -> Optional[Dict[str, Any]]:
    enabled = details.enabled if hasattr(details, "enabled") else bool(details.get("enabled"))
    if not enabled:
        return None
    return details.model_dump() if hasattr(details, "model_dump") else dict(details)


def _enabled_driver_entry_at(config: Config, target_index: int = 0) -> tuple[Optional[str], Dict[str, Any]]:
    enabled_seen = 0
    for entry in getattr(config, "driver_sources", []):
        for name, details in entry.items():
            dumped = _dump_enabled_entry(details)
            if dumped is None:
                continue
            if enabled_seen == target_index:
                return name, dumped
            enabled_seen += 1
    return None, {}


def _active_driver_index(driver: Optional[InstanceFallback[DriverInterface]], active: Any) -> Optional[int]:
    if driver is None or active is None:
        return None
    pinned = getattr(driver, "pinned_index", None)
    instances = getattr(driver, "instances", [])
    if pinned is not None and len(instances) == 1 and instances[0] is active:
        return pinned
    for idx, candidate in enumerate(instances):
        if candidate is active:
            return idx
    return None


def _read_reattach_params(active: Any, driver_type: str, *, strict: bool = False) -> Dict[str, Any]:
    getter = getattr(active, "get_reattach_params", None)
    if not callable(getter):
        return {}
    try:
        try:
            return getter(strict=strict) or {}
        except TypeError:
            return getter() or {}
    except OpticsError:
        if strict:
            raise
        return {}
    except Exception as exc:
        internal_logger.debug("Could not read reattach params from %s: %s", driver_type, exc)
        return {}


def _resolve_reattach_handle(reattach: Dict[str, Any], active: Any) -> Optional[str]:
    handle = reattach.get("session_id")
    if handle or active is None:
        return str(handle) if handle else None
    getter = getattr(active, "get_driver_session_id", None)
    if not callable(getter):
        return None
    try:
        resolved = getter()
    except NotImplementedError:
        return None
    return str(resolved) if resolved else None


def resolve_driver_binding(
    config: Config,
    driver: Optional[InstanceFallback[DriverInterface]] = None,
    *,
    strict: bool = False,
) -> Optional[DriverBinding]:
    """Resolve the session's ``DriverBinding`` from config and, when started, the live driver."""
    active = driver.active_instance if driver is not None else None
    active_idx = _active_driver_index(driver, active)
    cfg_name, cfg_entry = _enabled_driver_entry_at(config, active_idx if active_idx is not None else 0)
    if active is None and cfg_name is None:
        return None

    driver_type = getattr(active, "NAME", None) or cfg_name or "unknown"
    reattach = _read_reattach_params(active, str(driver_type), strict=strict) if active is not None else {}
    raw_caps = reattach.get("capabilities") or cfg_entry.get("capabilities") or {}
    capabilities = dict(raw_caps) if isinstance(raw_caps, dict) else {}
    endpoint = reattach.get("executor_url") or cfg_entry.get("url")
    reattach_handle = _resolve_reattach_handle(reattach, active)

    default_index = 0 if cfg_name is not None else None
    resolved_index = active_idx if active_idx is not None else default_index

    return DriverBinding(
        driver_type=str(driver_type),
        driver_index=resolved_index,
        endpoint=str(endpoint) if endpoint else None,
        reattach_handle=reattach_handle,
        capabilities=capabilities,
        device_id=_extract_device_id(capabilities),
        migratable=bool(getattr(active, "supports_session_migration", False)),
    )


def _encode_inline_templates(inline_templates: Dict[str, str]) -> Dict[str, str]:
    """Encode on-disk inline template files as base64 strings within the export byte cap."""
    encoded: Dict[str, str] = {}
    total_bytes = 0
    for name, path in inline_templates.items():
        if not path or not os.path.isfile(path):
            continue
        remaining = MAX_INLINE_TEMPLATE_BYTES - total_bytes
        with open(path, "rb") as stream:
            raw = stream.read(remaining + 1)
        if len(raw) > remaining:
            raise OpticsError(
                Code.E0304,
                message=f"Exported inline templates exceed the {MAX_INLINE_TEMPLATE_BYTES} byte limit.",
            )
        total_bytes += len(raw)
        encoded[name] = base64.b64encode(raw).decode("ascii")
    return encoded


def _materialize_inline_templates(
    encoded: Dict[str, str], session_dir: str
) -> Dict[str, str]:
    """Decode base64 template payloads into ``session_dir`` and return name -> file path."""
    restored: Dict[str, str] = {}
    total_bytes = 0
    os.makedirs(session_dir, exist_ok=True)
    for name, b64_value in encoded.items():
        try:
            safe_template_filename(name)
        except ValueError as exc:
            raise OpticsError(Code.E0501, message=f"Invalid template name '{name}': {exc}") from exc
        remaining = MAX_INLINE_TEMPLATE_BYTES - total_bytes
        max_b64_len = ((remaining + 2) // 3) * 4 if remaining > 0 else 0
        if not isinstance(b64_value, str) or len(b64_value) > max_b64_len:
            raise OpticsError(
                Code.E0304,
                message=f"Imported inline templates exceed the {MAX_INLINE_TEMPLATE_BYTES} byte limit.",
            )
        try:
            raw = base64.b64decode(b64_value, validate=True)
        except Exception as exc:
            raise OpticsError(Code.E0304, message=f"Invalid template payload for '{name}': {exc}") from exc
        image_size(raw)
        total_bytes += len(raw)
        if total_bytes > MAX_INLINE_TEMPLATE_BYTES:
            raise OpticsError(
                Code.E0304,
                message=f"Imported inline templates exceed the {MAX_INLINE_TEMPLATE_BYTES} byte limit.",
            )
        path = os.path.join(session_dir, f"{uuid.uuid4().hex}.png")
        Path(path).write_bytes(raw)
        restored[name] = path
    return restored


def reregister_element_secrets(elements: ElementData) -> None:
    """Restore ``ElementData.secrets`` markers after deserializing a SessionState or loading CSV elements."""
    for name, values in elements.elements.items():
        for value in values:
            register_marked_secret(value)
            register_secret(elements.secrets, name, value)


class SessionStore(ABC):
    """Abstract store for durable session state and instance leases."""

    @abstractmethod
    def put_state(self, state: SessionState) -> None:
        pass

    @abstractmethod
    def get_state(self, session_id: str) -> Optional[SessionState]:
        pass

    @abstractmethod
    def delete_state(self, session_id: str) -> None:
        pass

    @abstractmethod
    def list_states(self) -> Iterable[SessionState]:
        pass

    @abstractmethod
    def acquire_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        pass

    @abstractmethod
    def renew_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        pass

    @abstractmethod
    def release_lease(
        self, session_id: str, instance_id: str, expected_generation: Optional[int] = None
    ) -> None:
        pass

    @abstractmethod
    def claim_session(
        self, session_id: str, instance_id: str, ttl: float
    ) -> Tuple[Optional[SessionState], bool]:
        """Atomically inspect and claim a lease, returning ``(snapshot, acquired)``."""
        pass

    @abstractmethod
    def reserve_session(
        self, state: SessionState, instance_id: str, ttl: float
    ) -> Tuple[SessionState, bool, bool]:
        """Atomically reserve or claim ``state.session_id`` before construction."""
        pass

    @abstractmethod
    def save_fenced(
        self,
        state: SessionState,
        instance_id: str,
        expected_generation: int,
        *,
        detach: bool = False,
    ) -> SessionState:
        """Persist ``state`` atomically only when ``instance_id`` holds ``expected_generation``."""
        pass

    @abstractmethod
    def begin_stop(
        self, session_id: str, instance_id: str, expected_generation: Optional[int]
    ) -> Tuple[bool, Optional[int]]:
        """Atomically verify ownership and fence a stop transition before closing the backend."""
        pass

    @abstractmethod
    def delete_if_owner(
        self, session_id: str, instance_id: str, expected_generation: Optional[int] = None
    ) -> None:
        """Delete ``session_id`` atomically unless another instance holds an active or newer lease."""
        pass


def _is_held_by_other(state: SessionState, instance_id: str, now: float) -> bool:
    return (
        state.owner_instance_id is not None
        and state.owner_instance_id != instance_id
        and state.lease_expires_at is not None
        and state.lease_expires_at > now
    )


def _is_sticky_active_foreign(state: SessionState, instance_id: str) -> bool:
    return bool(
        state.status == SessionStatus.ACTIVE
        and state.driver_binding is not None
        and not state.driver_binding.migratable
        and state.owner_instance_id != instance_id
    )


class InMemorySessionStore(SessionStore):
    """Thread-safe in-memory ``SessionStore`` with cooperative lease tracking."""

    def __init__(self) -> None:
        self._states: Dict[str, SessionState] = {}
        self._lock = threading.RLock()

    def put_state(self, state: SessionState) -> None:
        with self._lock:
            self._states[state.session_id] = state.model_copy(deep=True)

    def get_state(self, session_id: str) -> Optional[SessionState]:
        with self._lock:
            state = self._states.get(session_id)
            return state.model_copy(deep=True) if state is not None else None

    def delete_state(self, session_id: str) -> None:
        with self._lock:
            self._states.pop(session_id, None)

    def list_states(self) -> Iterable[SessionState]:
        with self._lock:
            return [state.model_copy(deep=True) for state in self._states.values()]

    def acquire_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        with self._lock:
            now = time.time()
            state = self._states.get(session_id)
            if state is None:
                return True
            if _is_held_by_other(state, instance_id, now):
                return False
            state.lease_generation += 1
            state.owner_instance_id = instance_id
            state.lease_expires_at = now + ttl
            state.updated_at = now
            return True

    def claim_session(
        self, session_id: str, instance_id: str, ttl: float
    ) -> Tuple[Optional[SessionState], bool]:
        with self._lock:
            now = time.time()
            state = self._states.get(session_id)
            if state is None or state.status in (SessionStatus.TERMINATED, SessionStatus.CREATING):
                return None, False
            if _is_held_by_other(state, instance_id, now) or _is_sticky_active_foreign(state, instance_id):
                return state.model_copy(deep=True), False
            state.lease_generation += 1
            state.owner_instance_id = instance_id
            state.lease_expires_at = now + ttl
            state.updated_at = now
            return state.model_copy(deep=True), True

    def reserve_session(
        self, state: SessionState, instance_id: str, ttl: float
    ) -> Tuple[SessionState, bool, bool]:
        with self._lock:
            now = time.time()
            existing = self._states.get(state.session_id)
            if existing is None:
                reserved = SessionState(
                    session_id=state.session_id,
                    status=SessionStatus.CREATING,
                    owner_instance_id=instance_id,
                    lease_expires_at=now + ttl,
                    lease_generation=1,
                    created_at=now,
                    updated_at=now,
                )
                self._states[state.session_id] = reserved
                return reserved.model_copy(deep=True), True, False
            if _is_held_by_other(existing, instance_id, now) or _is_sticky_active_foreign(existing, instance_id):
                return existing.model_copy(deep=True), False, True
            existing.lease_generation += 1
            existing.owner_instance_id = instance_id
            existing.lease_expires_at = now + ttl
            existing.updated_at = now
            return existing.model_copy(deep=True), True, True

    def save_fenced(
        self,
        state: SessionState,
        instance_id: str,
        expected_generation: int,
        *,
        detach: bool = False,
    ) -> SessionState:
        with self._lock:
            existing = self._states.get(state.session_id)
            if existing is None:
                raise OpticsError(Code.E0702, message=_SESSION_NOT_FOUND)
            if existing.owner_instance_id != instance_id or existing.lease_generation != expected_generation:
                raise SessionOwnedElsewhere(state.session_id, existing.owner_instance_id)
            saved = state.model_copy(deep=True)
            if detach:
                saved.owner_instance_id = None
                saved.lease_expires_at = None
                saved.lease_generation = existing.lease_generation + 1
            else:
                saved.owner_instance_id = existing.owner_instance_id
                saved.lease_expires_at = existing.lease_expires_at
                saved.lease_generation = existing.lease_generation
            self._states[state.session_id] = saved
            return saved.model_copy(deep=True)

    def begin_stop(
        self,
        session_id: str,
        instance_id: str,
        expected_generation: Optional[int],
        ttl: float = DEFAULT_LEASE_TTL_S,
    ) -> Tuple[bool, Optional[int]]:
        with self._lock:
            now = time.time()
            existing = self._states.get(session_id)
            if existing is None:
                return True, None
            if _is_held_by_other(existing, instance_id, now):
                return False, None
            if expected_generation is not None and existing.lease_generation != expected_generation:
                return False, None
            existing.lease_generation += 1
            existing.owner_instance_id = instance_id
            existing.lease_expires_at = now + ttl
            existing.updated_at = now
            return True, existing.lease_generation

    def delete_if_owner(
        self, session_id: str, instance_id: str, expected_generation: Optional[int] = None
    ) -> None:
        with self._lock:
            existing = self._states.get(session_id)
            if existing is None:
                return
            if _is_held_by_other(existing, instance_id, time.time()):
                raise SessionOwnedElsewhere(session_id, existing.owner_instance_id)
            if expected_generation is not None and existing.lease_generation != expected_generation:
                raise SessionOwnedElsewhere(session_id, existing.owner_instance_id)
            self._states.pop(session_id, None)

    def renew_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        with self._lock:
            now = time.time()
            state = self._states.get(session_id)
            if state is None or state.status in (SessionStatus.TERMINATED, SessionStatus.CREATING):
                return False
            if state.owner_instance_id != instance_id:
                return False
            state.lease_expires_at = now + ttl
            state.updated_at = now
            return True

    def release_lease(
        self, session_id: str, instance_id: str, expected_generation: Optional[int] = None
    ) -> None:
        with self._lock:
            state = self._states.get(session_id)
            if state is None or state.owner_instance_id != instance_id:
                return
            if expected_generation is not None and state.lease_generation != expected_generation:
                return
            state.owner_instance_id = None
            state.lease_expires_at = None
            state.lease_generation += 1
            state.updated_at = time.time()


def create_session_store(kind: Optional[str] = None) -> SessionStore:
    """Instantiate the configured ``SessionStore`` implementation."""
    selected = (kind or os.getenv(ENV_SESSION_STORE, "memory")).strip().lower()
    if selected in ("memory", "in_memory", "inmemory"):
        return InMemorySessionStore()
    raise OpticsError(Code.E0501, message=f"Unsupported session store '{selected}'.")


class SessionHandler(ABC):
    """Abstract interface for session management."""

    @abstractmethod
    def create_session(
        self,
        config: Config,
        test_cases: Optional[TestCaseNode],
        modules: Optional[ModuleData],
        elements: Optional[ElementData],
        apis: Optional[ApiData],
        templates: Optional[TemplateData] = None,
        error_definitions: Optional[ErrorDefinitions] = None,
    ) -> str:
        pass

    @abstractmethod
    def get_session(self, session_id: str) -> Optional["Session"]:
        pass

    @abstractmethod
    def terminate_session(self, session_id: str) -> None:
        pass


class SessionTemplateResolver:
    """
    Resolves template names to filesystem paths using request overrides,
    session uploads, and project templates. Used by image detection so that
    execute requests can supply template images inline or via upload.
    """

    def __init__(self, session: "Session"):
        self._session = session

    def get_template_path(self, name: str) -> Optional[str]:
        """Return path for a template name; checks request overrides, then inline, then project."""
        overrides = getattr(self._session, "request_template_overrides", None) or {}
        path = overrides.get(name)
        if path is not None:
            return path
        inline = getattr(self._session, "inline_templates", None) or {}
        path = inline.get(name)
        if path is not None:
            return path
        if self._session.templates is not None:
            return self._session.templates.get_template_path(name)
        return None


def _is_confirmed_dead_error(exc: BaseException) -> bool:
    """True when failure proves the backend session has already ended."""
    try:
        from selenium.common.exceptions import InvalidSessionIdException as invalid_session_exc
    except ImportError:
        invalid_session_exc = ()  # type: ignore[assignment,misc]
    current: Optional[BaseException] = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if invalid_session_exc and isinstance(current, invalid_session_exc):
            return True
        if isinstance(current, OpticsError) and (current.meta or {}).get("dead_backend"):
            return True
        current = getattr(current, "cause", None) or current.__cause__
    return False


def _cleanup_single_driver(
    drv: DriverInterface, *, detach_only: bool, raise_on_error: bool
) -> Optional[Exception]:
    try:
        if detach_only:
            drv.detach()
        else:
            drv.terminate()
    except Exception as e:
        action = "detach" if detach_only else "terminate"
        internal_logger.warning("Failed to %s driver %s: %s", action, drv, e)
        if raise_on_error and not detach_only and not _is_confirmed_dead_error(e):
            return e
    return None


def _cleanup_built_runtime(
    driver: Optional[InstanceFallback[DriverInterface]],
    optics: Optional[OpticsBuilder],
    *,
    detach_only: bool,
    raise_on_error: bool = False,
) -> None:
    """Close or detach local drivers and element sources on runtime teardown or failed init."""
    target_driver = driver
    if target_driver is None and optics is not None:
        instances = getattr(optics, "_instances", None)
        if isinstance(instances, dict):
            target_driver = instances.get("driver")
    first_error: Optional[Exception] = None
    for drv in getattr(target_driver, "instances", [target_driver] if target_driver else []):
        err = _cleanup_single_driver(drv, detach_only=detach_only, raise_on_error=raise_on_error)
        if err is not None and first_error is None:
            first_error = err
    if first_error is not None:
        raise first_error
    if optics is not None:
        try:
            optics.close_element_sources()
        except Exception as e:
            internal_logger.warning("Failed to close the element sources: %s", e)


@dataclass
class SessionRuntime:
    """Process-local, non-serializable handles owned by the active worker instance."""

    session_dir: str
    config_handler: ConfigHandler
    event_sdk: EventSDK
    optics: OpticsBuilder
    driver: Optional[InstanceFallback[DriverInterface]]
    event_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    keyword_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    request_template_overrides: Dict[str, str] = field(default_factory=dict)
    inline_templates: Dict[str, str] = field(default_factory=dict)
    template_resolver: Optional[SessionTemplateResolver] = None
    workspace_needs_initial_frame: bool = False
    imported_existed: bool = False
    inflight_keyword_task: Optional["asyncio.Future[Any]"] = None
    state_lock: threading.RLock = field(default_factory=threading.RLock)


class Session:
    """Represents a single execution session split into durable ``state`` and local ``runtime``."""

    def __init__(
        self,
        session_id: str,
        config: Config,
        test_cases: Optional[TestCaseNode],
        modules: Optional[ModuleData],
        elements: Optional[ElementData],
        apis: Optional[ApiData],
        templates: Optional[TemplateData] = None,
        error_definitions: Optional[ErrorDefinitions] = None,
        *,
        _state: Optional[SessionState] = None,
        _reattach_binding: Optional[DriverBinding] = None,
        _strict_attach: bool = True,
    ):
        self.session_id = session_id
        session_dir = tempfile.mkdtemp(prefix="optics_session_")
        try:
            self.state = _state.model_copy(deep=True) if _state is not None else SessionState(session_id=session_id)
            self.test_cases = test_cases
            self.templates = templates
            if _state is None:
                self.state.modules = modules
                self.state.elements = elements
                self.state.apis = apis
                self.state.error_definitions = error_definitions
            elif self.state.elements is not None:
                reregister_element_secrets(self.state.elements)
            materialized_templates = (
                _materialize_inline_templates(self.state.inline_templates, session_dir)
                if self.state.inline_templates
                else {}
            )
            self.runtime = self._build_runtime(
                session_dir,
                config,
                reattach_binding=_reattach_binding,
                strict_attach=_strict_attach,
            )
            self.runtime.inline_templates.update(materialized_templates)
            self.runtime.workspace_needs_initial_frame = _state is not None
            self.refresh_state(include_templates=False)
        except BaseException:
            built_runtime = getattr(self, "runtime", None)
            if built_runtime is not None:
                _cleanup_built_runtime(
                    built_runtime.driver,
                    built_runtime.optics,
                    detach_only=bool(_reattach_binding),
                )
            _release(session_id, session_dir)
            raise

    @classmethod
    def from_state(
        cls,
        state: SessionState,
        *,
        strict: bool = True,
        templates: Optional[TemplateData] = None,
    ) -> "Session":
        """Reconstruct a live ``Session`` on this instance from a durable ``SessionState``."""
        config = config_from(state.config) if state.config else Config()
        return cls(
            state.session_id,
            config,
            test_cases=None,
            modules=state.modules,
            elements=state.elements,
            apis=state.apis,
            templates=templates,
            error_definitions=state.error_definitions,
            _state=state,
            _reattach_binding=state.driver_binding,
            _strict_attach=strict,
        )

    def _build_runtime(
        self,
        session_dir: str,
        config: Config,
        *,
        reattach_binding: Optional[DriverBinding] = None,
        strict_attach: bool = True,
    ) -> SessionRuntime:
        if config.remote_caller:
            # A remote caller must not choose where the server writes, and a rehydrated
            # session cannot reuse another worker's deleted temp directory.
            config.execution_output_path = os.path.join(session_dir, "output")
            os.makedirs(config.execution_output_path, exist_ok=True)
        config_handler = ConfigHandler(config)
        resolved_config = config_handler.config

        enabled_driver_configs = _get_enabled_config_list(resolved_config, "driver_sources")
        enabled_element_configs = _get_enabled_config_list(resolved_config, "elements_sources")
        enabled_text_configs = _get_enabled_config_list(resolved_config, "text_detection")
        enabled_image_configs = _get_enabled_config_list(resolved_config, "image_detection")
        enabled_llm_configs = _get_enabled_config_list(resolved_config, "llm_models")

        event_sdk = EventSDK(config_handler)
        resolver = SessionTemplateResolver(self)
        runtime = SessionRuntime(
            session_dir=session_dir,
            config_handler=config_handler,
            event_sdk=event_sdk,
            optics=None,  # type: ignore[arg-type]
            driver=None,
            template_resolver=resolver,
        )
        self.runtime = runtime
        optics = OpticsBuilder(self)
        runtime.optics = optics
        optics.add_driver(enabled_driver_configs)
        optics.add_element_source(enabled_element_configs)
        optics.add_text_detection(enabled_text_configs)
        optics.add_image_detection(
            enabled_image_configs, resolved_config.project_path or "", resolver
        )
        optics.add_llm(enabled_llm_configs)
        _maybe_setup_junit(resolved_config, self.session_id, resolved_config.execution_output_path)

        expects_reattach = bool(strict_attach and reattach_binding and reattach_binding.migratable)
        if expects_reattach and not enabled_driver_configs:
            raise OpticsError(Code.E0102, message="Cannot strictly reattach session without an enabled driver.")
        if expects_reattach and (reattach_binding is None or not reattach_binding.reattach_handle):
            raise OpticsError(Code.E0102, message="Cannot strictly reattach migratable session without a handle.")
        if enabled_driver_configs:
            if reattach_binding and reattach_binding.migratable and reattach_binding.reattach_handle:
                runtime.driver = optics.reattach_driver(reattach_binding, strict=strict_attach)
            else:
                runtime.driver = optics.get_driver()
        return runtime

    def refresh_state(
        self, *, include_templates: bool = False, strict_binding: bool = False
    ) -> SessionState:
        """Synchronize mutable runtime/session attributes back into ``self.state``."""
        self.state.config = self.config.model_dump(mode="json")
        binding = resolve_driver_binding(self.config, self.driver, strict=strict_binding)
        if binding is not None:
            self.state.driver_binding = binding
        if include_templates:
            self.state.inline_templates = _encode_inline_templates(self.runtime.inline_templates)
        self.state.updated_at = time.time()
        return self.state

    @property
    def config_handler(self) -> ConfigHandler:
        return self.runtime.config_handler

    @property
    def config(self) -> Config:
        return self.runtime.config_handler.config

    @config.setter
    def config(self, value: Config) -> None:
        self.runtime.config_handler.config = value

    @property
    def modules(self) -> Optional[ModuleData]:
        return self.state.modules

    @modules.setter
    def modules(self, value: Optional[ModuleData]) -> None:
        self.state.modules = value

    @property
    def elements(self) -> Optional[ElementData]:
        return self.state.elements

    @elements.setter
    def elements(self, value: Optional[ElementData]) -> None:
        self.state.elements = value

    @property
    def apis(self) -> Optional[ApiData]:
        return self.state.apis

    @apis.setter
    def apis(self, value: Optional[ApiData]) -> None:
        self.state.apis = value

    @property
    def error_definitions(self) -> Optional[ErrorDefinitions]:
        return self.state.error_definitions

    @error_definitions.setter
    def error_definitions(self, value: Optional[ErrorDefinitions]) -> None:
        self.state.error_definitions = value

    @property
    def event_sdk(self) -> EventSDK:
        return self.runtime.event_sdk

    @property
    def optics(self) -> OpticsBuilder:
        return self.runtime.optics

    @property
    def driver(self) -> Optional[InstanceFallback[DriverInterface]]:
        return self.runtime.driver

    @driver.setter
    def driver(self, value: Optional[InstanceFallback[DriverInterface]]) -> None:
        self.runtime.driver = value

    @property
    def event_queue(self) -> asyncio.Queue:
        return self.runtime.event_queue

    @property
    def keyword_lock(self) -> asyncio.Lock:
        return self.runtime.keyword_lock

    @property
    def _session_dir(self) -> str:
        return self.runtime.session_dir

    @property
    def request_template_overrides(self) -> Dict[str, str]:
        return self.runtime.request_template_overrides

    @property
    def inline_templates(self) -> Dict[str, str]:
        return self.runtime.inline_templates

    @property
    def _template_resolver(self) -> Optional[SessionTemplateResolver]:
        return self.runtime.template_resolver


class SessionManager(SessionHandler):
    """Cache + rehydrator over a ``SessionStore`` for local and stateless hosted execution."""

    def __init__(
        self,
        store: Optional[SessionStore] = None,
        instance_id: Optional[str] = None,
        lease_ttl_s: float = DEFAULT_LEASE_TTL_S,
    ) -> None:
        self.store: SessionStore = store if store is not None else InMemorySessionStore()
        self.instance_id: str = instance_id or f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.lease_ttl_s = lease_ttl_s
        self.sessions: Dict[str, Session] = {}
        self._busy_counts: Dict[str, int] = {}
        self._busy_owners: Dict[str, Session] = {}
        self._busy_timers: Dict[str, threading.Timer] = {}
        self._busy_lock = threading.Lock()
        self._id_locks_guard = threading.Lock()
        self._id_locks: Dict[str, Tuple[threading.RLock, int]] = {}

    @contextlib.contextmanager
    def _session_transition(self, session_id: str):
        """Serialize same-instance lifecycle transitions for ``session_id``."""
        with self._id_locks_guard:
            lock, refcount = self._id_locks.get(session_id) or (threading.RLock(), 0)
            self._id_locks[session_id] = (lock, refcount + 1)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._id_locks_guard:
                cur_lock, cur_refs = self._id_locks[session_id]
                if cur_refs <= 1:
                    self._id_locks.pop(session_id, None)
                else:
                    self._id_locks[session_id] = (cur_lock, cur_refs - 1)

    def create_session(
        self,
        config: Config,
        test_cases: Optional[TestCaseNode],
        modules: Optional[ModuleData],
        elements: Optional[ElementData],
        apis: Optional[ApiData],
        templates: Optional[TemplateData] = None,
        error_definitions: Optional[ErrorDefinitions] = None,
    ) -> str:
        """Create a new session, persist its state to the store, and cache its local runtime."""
        session_id = str(uuid.uuid4())
        session = Session(
            session_id,
            config,
            test_cases,
            modules,
            elements,
            apis,
            templates,
            error_definitions,
        )
        now = time.time()
        session.state.status = SessionStatus.ACTIVE
        session.state.owner_instance_id = self.instance_id
        session.state.lease_expires_at = now + self.lease_ttl_s
        session.state.lease_generation = 1
        session.refresh_state(include_templates=False)
        try:
            self.store.put_state(session.state)
        except BaseException:
            self._teardown_local_runtime(session, detach_only=False)
            raise
        self.sessions[session_id] = session
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """Return the process-local cached ``Session``, or None if not active in this process."""
        return self.sessions.get(session_id)

    def _invalidate_local_session(self, session_id: str, session: Session) -> Optional[Session]:
        """Drop a local session whose lease expired or moved elsewhere, without killing the backend."""
        with self._session_transition(session_id):
            with self._busy_lock:
                if self.sessions.get(session_id) is not session:
                    return self.sessions.get(session_id)
                self._busy_counts.pop(session_id, None)
                self._busy_owners.pop(session_id, None)
                self._cancel_lease_heartbeat(session_id)
                self.sessions.pop(session_id, None)
            self._teardown_local_runtime(session, detach_only=True)
        current = self.store.get_state(session_id)
        if current is None or current.status in (SessionStatus.TERMINATED, SessionStatus.DETACHED):
            return None
        if current.owner_instance_id == self.instance_id:
            return None
        raise SessionOwnedElsewhere(session_id, current.owner_instance_id)

    def _cancel_lease_heartbeat(self, session_id: str) -> None:
        timer = self._busy_timers.pop(session_id, None)
        if timer is not None:
            timer.cancel()

    def _schedule_lease_heartbeat(self, session_id: str, session: Session) -> None:
        self._cancel_lease_heartbeat(session_id)
        if self.lease_ttl_s <= 0:
            return
        interval = max(0.05, min(self.lease_ttl_s / 3.0, 30.0))
        timer = threading.Timer(interval, self._renew_busy_lease_tick, args=(session_id, session))
        timer.daemon = True
        self._busy_timers[session_id] = timer
        timer.start()

    def _renew_busy_lease_tick(self, session_id: str, session: Session) -> None:
        with self._busy_lock:
            if (
                self.sessions.get(session_id) is not session
                or self._busy_owners.get(session_id) is not session
                or self._busy_counts.get(session_id, 0) <= 0
            ):
                self._busy_timers.pop(session_id, None)
                return
        try:
            renewed = self.store.renew_lease(session_id, self.instance_id, self.lease_ttl_s)
        except Exception as exc:
            internal_logger.debug("Busy lease renewal failed for %s: %s", session_id, exc)
            renewed = False
        with self._busy_lock:
            if (
                self.sessions.get(session_id) is not session
                or self._busy_owners.get(session_id) is not session
                or self._busy_counts.get(session_id, 0) <= 0
            ):
                self._busy_timers.pop(session_id, None)
                return
            if renewed:
                self._schedule_lease_heartbeat(session_id, session)
            else:
                self._busy_timers.pop(session_id, None)

    @staticmethod
    def _state_lock_for(session: Session):
        runtime = getattr(session, "runtime", None)
        lock = getattr(runtime, "state_lock", None)
        return lock if lock is not None else contextlib.nullcontext()

    def _save_owned_state(
        self,
        session: Session,
        *,
        include_templates: bool = False,
        detach: bool = False,
        strict_binding: bool = False,
    ) -> SessionState:
        with self._state_lock_for(session):
            state = session.refresh_state(
                include_templates=include_templates, strict_binding=strict_binding
            )
            saved = self.store.save_fenced(
                state,
                self.instance_id,
                session.state.lease_generation,
                detach=detach,
            )
            session.state.owner_instance_id = saved.owner_instance_id
            session.state.lease_expires_at = saved.lease_expires_at
            session.state.lease_generation = saved.lease_generation
            return saved

    def _get_live_cached_session(self, session_id: str) -> Optional[Session]:
        cached = self.get_session(session_id)
        if cached is None or not hasattr(cached, "state"):
            return cached
        if not self.store.renew_lease(session_id, self.instance_id, self.lease_ttl_s):
            return self._invalidate_local_session(session_id, cached)
        return cached

    def is_session_owned_locally(self, session_id: str, session: Session) -> bool:
        """Verify ``session`` is still active locally and renew its store lease; invalidate on loss."""
        with self._session_transition(session_id):
            if self.sessions.get(session_id) is not session:
                return False
            if self.store.renew_lease(session_id, self.instance_id, self.lease_ttl_s):
                return True
        try:
            self._invalidate_local_session(session_id, session)
        except SessionOwnedElsewhere:
            return False
        return False

    def _raise_claim_refusal(self, session_id: str, claimed: SessionState) -> None:
        if _is_sticky_active_foreign(claimed, self.instance_id):
            expired = claimed.lease_expires_at is None or claimed.lease_expires_at <= time.time()
            if expired and claimed.driver_binding is not None:
                raise SessionConflictError(
                    Code.E0105,
                    message=(
                        f"Session '{session_id}' uses non-migratable driver "
                        f"'{claimed.driver_binding.driver_type}' and cannot be taken over after lease expiry."
                    ),
                )
        raise SessionOwnedElsewhere(session_id, claimed.owner_instance_id)

    def get_or_rehydrate(self, session_id: str, *, strict: bool = True) -> Optional[Session]:
        """Return the local session or reconstruct and reattach it from ``SessionStore``."""
        with self._session_transition(session_id):
            cached = self._get_live_cached_session(session_id)
            if cached is not None:
                return cached

            claimed, ok = self.store.claim_session(session_id, self.instance_id, self.lease_ttl_s)
            if claimed is None or claimed.status == SessionStatus.CREATING:
                return None
            if not ok:
                self._raise_claim_refusal(session_id, claimed)

            session: Optional[Session] = None
            try:
                session = Session.from_state(claimed, strict=strict)
                session.state.status = SessionStatus.ACTIVE
                session.state.busy = False
                self._save_owned_state(session, include_templates=False)
            except BaseException:
                if session is not None:
                    self._teardown_local_runtime(session, detach_only=True)
                self.store.release_lease(
                    session_id, self.instance_id, expected_generation=claimed.lease_generation
                )
                raise
            self.sessions[session_id] = session
            return session

    def sync_state(
        self,
        session_id: str,
        *,
        include_templates: bool = False,
        expected_session: Optional[Session] = None,
    ) -> Optional[SessionState]:
        """Persist the latest mutable session state into ``self.store``."""
        session = self.sessions.get(session_id)
        if expected_session is not None and session is not expected_session:
            return None
        if session is None:
            return self.store.get_state(session_id)
        if not hasattr(session, "refresh_state"):
            return None
        saved = self._save_owned_state(session, include_templates=include_templates)
        if not self.store.renew_lease(session_id, self.instance_id, self.lease_ttl_s):
            return saved.model_copy(deep=True)
        refreshed = self.store.get_state(session_id) or saved
        with self._state_lock_for(session):
            if refreshed.owner_instance_id == self.instance_id:
                session.state.lease_expires_at = refreshed.lease_expires_at
        return refreshed.model_copy(deep=True)

    def _write_busy_state(self, session: Session, busy: bool) -> None:
        with self._state_lock_for(session):
            session.state.busy = busy
            session.state.updated_at = time.time()
            saved = self.store.save_fenced(
                session.state,
                self.instance_id,
                session.state.lease_generation,
            )
            session.state.lease_expires_at = saved.lease_expires_at

    def set_busy(self, session_id: str, busy: bool) -> None:
        """Mark whether a session has in-flight keyword execution or open SSE streams."""
        session = self.sessions.get(session_id)
        if session is None:
            return
        self._write_busy_state(session, busy)

    def acquire_busy(self, session_id: str, session: Optional[Session] = None) -> None:
        """Increment the active work count for ``session_id`` and mark it busy."""
        with self._busy_lock:
            current = self.sessions.get(session_id)
            if current is None or (session is not None and current is not session):
                raise OpticsError(Code.E0702, message=_SESSION_NOT_FOUND)
            if self._busy_owners.get(session_id) is not current:
                self._busy_counts[session_id] = 0
                self._busy_owners[session_id] = current
            prev_busy = current.state.busy
            self._busy_counts[session_id] = self._busy_counts.get(session_id, 0) + 1
            try:
                self._write_busy_state(current, True)
            except BaseException:
                current.state.busy = prev_busy
                count = self._busy_counts.get(session_id, 0)
                if count <= 1:
                    self._busy_counts.pop(session_id, None)
                    self._busy_owners.pop(session_id, None)
                    self._cancel_lease_heartbeat(session_id)
                else:
                    self._busy_counts[session_id] = count - 1
                raise
            if self._busy_counts.get(session_id) == 1:
                self._schedule_lease_heartbeat(session_id, current)

    def release_busy(self, session_id: str, session: Optional[Session] = None) -> None:
        """Decrement the active work count for ``session_id`` and clear busy when idle."""
        with self._busy_lock:
            current = self.sessions.get(session_id)
            owner = self._busy_owners.get(session_id)
            if session is not None and (current is not session or owner is not session):
                return
            count = self._busy_counts.get(session_id, 0)
            if count > 1:
                self._busy_counts[session_id] = count - 1
                return
            self._busy_counts.pop(session_id, None)
            self._busy_owners.pop(session_id, None)
            self._cancel_lease_heartbeat(session_id)
            if current is None:
                return
            try:
                self._write_busy_state(current, False)
            except OpticsError as e:
                internal_logger.debug("Skipping stale busy release for %s: %s", session_id, e)

    def export_state(self, session_id: str) -> Optional[SessionState]:
        """Return a fully serializable snapshot of the session (with inline template bytes)."""
        session = self.sessions.get(session_id)
        if session is not None:
            return self._save_owned_state(session, include_templates=True, strict_binding=True)
        return self.store.get_state(session_id)

    def _rollback_import(
        self,
        sid: str,
        existed: bool,
        lease_generation: int,
        session: Optional[Session],
    ) -> None:
        if session is not None:
            self._teardown_local_runtime(session, detach_only=True)
        if existed:
            self.store.release_lease(sid, self.instance_id, expected_generation=lease_generation)
        else:
            try:
                self.store.delete_if_owner(sid, self.instance_id, expected_generation=lease_generation)
            except OpticsError:
                pass

    def create_session_from_state(
        self,
        state: SessionState,
        *,
        strict: bool = True,
        templates: Optional[TemplateData] = None,
    ) -> str:
        """Reconstruct a session on this instance from an exported ``SessionState``."""
        sid = state.session_id
        with self._session_transition(sid):
            if sid in self.sessions:
                raise SessionConflictError(
                    Code.E0701,
                    message=f"Session '{sid}' is already active on this instance.",
                )
            reserved, ok, existed = self.store.reserve_session(state, self.instance_id, self.lease_ttl_s)
            if not ok:
                self._raise_claim_refusal(sid, reserved)

            imported = state.model_copy(deep=True)
            imported.owner_instance_id = self.instance_id
            imported.lease_expires_at = reserved.lease_expires_at
            imported.lease_generation = reserved.lease_generation
            session: Optional[Session] = None
            try:
                session = Session.from_state(imported, strict=strict, templates=templates)
                session.runtime.imported_existed = existed
                session.state.status = SessionStatus.ACTIVE
                session.state.busy = False
                self._save_owned_state(session, include_templates=False)
            except BaseException:
                self._rollback_import(sid, existed, reserved.lease_generation, session)
                raise
            self.sessions[sid] = session
            return sid

    def _teardown_local_runtime(
        self, session: Session, *, detach_only: bool, raise_on_error: bool = False
    ) -> None:
        _cleanup_built_runtime(
            getattr(session, "driver", None),
            getattr(session, "optics", None),
            detach_only=detach_only,
            raise_on_error=raise_on_error,
        )
        inline = getattr(session, "inline_templates", None)
        if inline is not None:
            inline.clear()
        _release(getattr(session, "session_id", ""), getattr(session, "_session_dir", None))

    @staticmethod
    def _detached_status_for_state(
        session_id: str, state: SessionState, *, require_migratable: bool
    ) -> SessionStatus:
        binding = state.driver_binding
        if binding is None:
            if require_migratable:
                raise SessionConflictError(
                    Code.E0105,
                    message=f"Session '{session_id}' uses a non-migratable driver and cannot migrate.",
                )
            return SessionStatus.DETACHED
        if not binding.migratable:
            if require_migratable:
                raise SessionConflictError(
                    Code.E0105,
                    message=f"Session '{session_id}' uses a non-migratable driver and cannot migrate.",
                )
            return SessionStatus.TERMINATED
        if not binding.reattach_handle:
            if require_migratable:
                raise SessionConflictError(
                    Code.E0105,
                    message=f"Session '{session_id}' has no live backend reattach handle to migrate.",
                )
            return SessionStatus.DETACHED
        return SessionStatus.DETACHED

    def detach_session(self, session_id: str, *, require_migratable: bool = False) -> SessionState:
        """Drop local runtime handles and release lease, preserving migratable backend sessions."""
        with self._session_transition(session_id):
            session = self.get_or_rehydrate(session_id)
            if session is None:
                raise OpticsError(Code.E0702, message=_SESSION_NOT_FOUND)
            with self._busy_lock:
                if self._busy_counts.get(session_id, 0) > 0 or session.state.busy:
                    raise SessionConflictError(
                        Code.E0701,
                        message=f"Session '{session_id}' is busy and cannot be migrated while running.",
                    )
                if self.sessions.get(session_id) is not session:
                    raise OpticsError(Code.E0702, message=_SESSION_NOT_FOUND)

            with self._state_lock_for(session):
                if session.state.busy:
                    raise SessionConflictError(
                        Code.E0701,
                        message=f"Session '{session_id}' is busy and cannot be migrated while running.",
                    )
                state = session.refresh_state(include_templates=True, strict_binding=True)
                target_status = self._detached_status_for_state(
                    session_id, state, require_migratable=require_migratable
                )
                state.busy = False
                state.status = target_status
                state.updated_at = time.time()
                saved = self.store.save_fenced(
                    state,
                    self.instance_id,
                    state.lease_generation,
                    detach=True,
                )

            with self._busy_lock:
                self._busy_counts.pop(session_id, None)
                self._busy_owners.pop(session_id, None)
                self._cancel_lease_heartbeat(session_id)
                self.sessions.pop(session_id, None)

            self._teardown_local_runtime(session, detach_only=True)
            return saved.model_copy(deep=True)

    def prepare_stop_or_cleanup_dead(
        self, session_id: str, is_dead_backend: Callable[[BaseException], bool]
    ) -> Tuple[Optional[Session], bool]:
        """Prepare a session for stop, returning ``(session, existed)`` and deleting confirmed-dead detached records."""
        with self._session_transition(session_id):
            local = self._get_live_cached_session(session_id)
            if local is not None:
                return local, True
            claimed, ok = self.store.claim_session(session_id, self.instance_id, self.lease_ttl_s)
            if claimed is None or claimed.status == SessionStatus.CREATING:
                return None, False
            if not ok:
                self._raise_claim_refusal(session_id, claimed)
            session: Optional[Session] = None
            try:
                session = Session.from_state(claimed, strict=True)
                session.state.status = SessionStatus.ACTIVE
                session.state.busy = False
                self._save_owned_state(session, include_templates=False)
            except BaseException as exc:
                if session is not None:
                    self._teardown_local_runtime(session, detach_only=True)
                if session is None and is_dead_backend(exc):
                    self.store.delete_if_owner(
                        session_id, self.instance_id, expected_generation=claimed.lease_generation
                    )
                    return None, True
                self.store.release_lease(
                    session_id, self.instance_id, expected_generation=claimed.lease_generation
                )
                raise
            self.sessions[session_id] = session
            return session, True

    def release_unstarted_session(
        self, session_id: str, expected_session: Optional[Session] = None
    ) -> None:
        """Drop a locally imported session from cache without terminating its backend."""
        with self._session_transition(session_id):
            with self._busy_lock:
                current = self.sessions.get(session_id)
                if expected_session is not None and current is not expected_session:
                    return
                self._busy_counts.pop(session_id, None)
                self._busy_owners.pop(session_id, None)
                self._cancel_lease_heartbeat(session_id)
                self.sessions.pop(session_id, None)
            expected_generation: Optional[int] = None
            existed = False
            if current is not None:
                expected_generation = current.state.lease_generation
                existed = bool(getattr(getattr(current, "runtime", None), "imported_existed", False))
                self._teardown_local_runtime(current, detach_only=True)
            else:
                _release(session_id, None)
            if existed:
                self.store.release_lease(
                    session_id, self.instance_id, expected_generation=expected_generation
                )
            else:
                self.store.delete_if_owner(
                    session_id, self.instance_id, expected_generation=expected_generation
                )

    def _terminate_owned_session(self, session_id: str, session: Session) -> None:
        expected_gen = session.state.lease_generation if hasattr(session, "state") else None
        owned, stop_gen = (
            self.store.begin_stop(session_id, self.instance_id, expected_gen, ttl=self.lease_ttl_s)
            if expected_gen is not None
            else (True, None)
        )
        if not owned:
            self._teardown_local_runtime(session, detach_only=True)
            current = self.store.get_state(session_id)
            raise SessionOwnedElsewhere(
                session_id, current.owner_instance_id if current is not None else None
            )
        try:
            self._teardown_local_runtime(session, detach_only=False, raise_on_error=True)
        except Exception:
            if hasattr(session, "state") and stop_gen is not None:
                session.state.lease_generation = stop_gen
            with self._busy_lock:
                if session_id not in self.sessions:
                    self.sessions[session_id] = session
            raise
        if stop_gen is not None:
            self.store.delete_if_owner(
                session_id, self.instance_id, expected_generation=stop_gen
            )

    def terminate_session(self, session_id: str, expected_session: Optional[Session] = None) -> None:
        """Terminate a session, close its drivers, and delete its state from the store."""
        with self._session_transition(session_id):
            with self._busy_lock:
                current = self.sessions.get(session_id)
                if expected_session is not None and current is not expected_session:
                    raise SessionConflictError(
                        Code.E0702,
                        message=f"Session '{session_id}' runtime was already replaced or stopped.",
                    )
                self._busy_counts.pop(session_id, None)
                self._busy_owners.pop(session_id, None)
                self._cancel_lease_heartbeat(session_id)
                session: Session | None = self.sessions.pop(session_id, None)
            if session is not None:
                self._terminate_owned_session(session_id, session)
            else:
                stored = self.store.get_state(session_id)
                if (
                    stored is not None
                    and stored.status == SessionStatus.DETACHED
                    and stored.driver_binding is not None
                    and stored.driver_binding.migratable
                    and stored.driver_binding.reattach_handle
                ):
                    prepared, _ = self.prepare_stop_or_cleanup_dead(
                        session_id, _is_confirmed_dead_error
                    )
                    if prepared is not None:
                        with self._busy_lock:
                            self.sessions.pop(session_id, None)
                        self._terminate_owned_session(session_id, prepared)
                    return
                _release(session_id, None)
                self.store.delete_if_owner(session_id, self.instance_id)

    def terminate_all(self) -> None:
        """Terminate every local session; one session failing to close does not spare the rest."""
        with self._busy_lock:
            session_ids = list(self.sessions)
        for session_id in session_ids:
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)
