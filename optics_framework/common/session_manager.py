import asyncio
import base64
import binascii
import os
import re
import shutil
import tempfile
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from optics_framework.common.Junit_eventhandler import cleanup_junit, setup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.logging_config import internal_logger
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

MAX_INLINE_TEMPLATE_BYTES = 10 * 1024 * 1024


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


def _safe_inline_filename(index: int, name: str) -> str:
    raw_base = os.path.basename(name.rstrip("/\\"))
    sanitized = re.sub(r"[^a-zA-Z0-9_.-]", "_", raw_base).strip("._")
    if not sanitized or sanitized in (".", ".."):
        sanitized = "template"
    if len(sanitized) > 120:
        sanitized = sanitized[:120]
    return f"{index:04d}_{sanitized}"


def _decode_inline_templates(
    inline_templates_b64: Optional[Dict[str, str]],
) -> list[tuple[str, str, bytes]]:
    if not inline_templates_b64:
        return []
    decoded: list[tuple[str, str, bytes]] = []
    total_bytes = 0
    for idx, (name, encoded) in enumerate(inline_templates_b64.items()):
        try:
            raw = base64.b64decode(encoded)
        except (binascii.Error, ValueError, TypeError) as exc:
            raise OpticsError(
                Code.E0503,
                message=f"Invalid base64 encoding for inline template '{name}'.",
            ) from exc
        total_bytes += len(raw)
        if total_bytes > MAX_INLINE_TEMPLATE_BYTES:
            raise OpticsError(
                Code.E0503,
                message=f"Inline templates exceed {MAX_INLINE_TEMPLATE_BYTES} byte limit.",
            )
        decoded.append((name, _safe_inline_filename(idx, name), raw))
    return decoded


def _config_driver_entry(item: Dict[str, Any]) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    driver_name = next(iter(item.keys()), None)
    details = item.get(driver_name, {}) if driver_name else {}
    if not isinstance(details, dict):
        return driver_name, None, None
    endpoint = details.get("url") or details.get("endpoint")
    caps = details.get("capabilities") or {}
    device_id = (caps.get("udid") or caps.get("deviceName")) if isinstance(caps, dict) else None
    return driver_name, endpoint, device_id


def _find_matching_config(idx: int, inst: Any, enabled: list) -> Optional[Dict[str, Any]]:
    inst_name = getattr(inst, "NAME", None)
    if idx < len(enabled):
        cfg = enabled[idx]
        if not inst_name or inst_name in cfg:
            return cfg
    if inst_name:
        for cfg in enabled:
            if inst_name in cfg:
                return cfg
    return enabled[idx] if idx < len(enabled) else None


def _instance_binding(idx: int, inst: Any, enabled: list) -> Dict[str, Any]:
    matched_cfg = _find_matching_config(idx, inst, enabled)
    if matched_cfg is not None:
        driver_name, endpoint, device_id = _config_driver_entry(matched_cfg)
    else:
        driver_name = getattr(inst, "NAME", None) or type(inst).__name__.lower()
        endpoint = None
        device_id = None
    migratable = bool(getattr(inst, "supports_session_migration", False))
    params = dict(inst.get_reattach_params() or {}) if migratable else {}
    if migratable:
        endpoint = params.get("endpoint", endpoint)
        device_id = params.get("device_id", device_id)
    return {
        "index": idx,
        "driver_name": driver_name,
        "endpoint": endpoint,
        "device_id": device_id,
        "migratable": migratable,
        "reattach_params": params,
        "inst": inst,
    }


def _select_primary_entry(entries: list[Dict[str, Any]], active_inst: Any) -> Dict[str, Any]:
    for entry in entries:
        if entry["inst"] is active_inst and entry["migratable"]:
            return entry
    for entry in entries:
        if entry["migratable"]:
            return entry
    return entries[0]


def resolve_driver_binding(config: Config, driver: Any = None) -> DriverBinding:
    """Layer-3 seam: resolve concrete driver placement and migration capability from config/driver."""
    enabled = _get_enabled_config_list(config, "driver_sources")
    instances = list(getattr(driver, "instances", [driver])) if driver is not None else []
    if not instances:
        driver_name, endpoint, device_id = _config_driver_entry(enabled[0]) if enabled else (None, None, None)
        return DriverBinding(driver_name=driver_name, endpoint=endpoint, device_id=device_id)

    entries = [_instance_binding(idx, inst, enabled) for idx, inst in enumerate(instances)]
    primary = _select_primary_entry(entries, getattr(driver, "active_instance", None))
    reattach_params: Dict[str, Any] = dict(primary["reattach_params"])
    if len(entries) > 1 and any(e["migratable"] for e in entries):
        reattach_params["__drivers__"] = [
            {
                "index": e["index"],
                "driver_name": e["driver_name"],
                "migratable": e["migratable"],
                "reattach_params": e["reattach_params"],
            }
            for e in entries
        ]

    return DriverBinding(
        driver_name=primary["driver_name"],
        endpoint=primary["endpoint"],
        device_id=primary["device_id"],
        migratable=primary["migratable"],
        reattach_params=reattach_params,
    )


class SessionOwnedElsewhere(OpticsError):
    """Raised when a session lease is already held by another instance."""

    def __init__(self, session_id: str):
        super().__init__(Code.E0601, message=f"Session {session_id} is owned by another instance.")


class SessionStore(ABC):
    """Pluggable store interface for durable SessionState and instance leases."""

    @abstractmethod
    def get_state(self, session_id: str) -> Optional[SessionState]:
        pass

    @abstractmethod
    def save_state(self, state: SessionState) -> None:
        pass

    @abstractmethod
    def delete_state(self, session_id: str) -> None:
        pass

    @abstractmethod
    def list_session_ids(self) -> list[str]:
        pass

    @abstractmethod
    def acquire_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
        pass

    @abstractmethod
    def renew_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
        pass

    @abstractmethod
    def release_lease(self, session_id: str, instance_id: str) -> None:
        pass


class InMemorySessionStore(SessionStore):
    """Single-process in-memory SessionStore for Layer 1; leases always succeed."""

    def __init__(self) -> None:
        self._states: Dict[str, SessionState] = {}
        self._leases: Dict[str, str] = {}

    def get_state(self, session_id: str) -> Optional[SessionState]:
        state = self._states.get(session_id)
        return state.model_copy(deep=True) if state is not None else None

    def save_state(self, state: SessionState) -> None:
        self._states[state.session_id] = state.model_copy(deep=True)

    def delete_state(self, session_id: str) -> None:
        self._states.pop(session_id, None)
        self._leases.pop(session_id, None)

    def list_session_ids(self) -> list[str]:
        return list(self._states.keys())

    def acquire_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
        self._leases[session_id] = instance_id
        if session_id in self._states:
            self._states[session_id].owner_instance_id = instance_id
        return True

    def renew_lease(self, session_id: str, instance_id: str, ttl: float = 60.0) -> bool:
        return True

    def release_lease(self, session_id: str, instance_id: str) -> None:
        if self._leases.get(session_id) == instance_id:
            self._leases.pop(session_id, None)


@dataclass
class SessionRuntime:
    """Non-serializable live handles bound to a single server process."""

    session_dir: str
    config_handler: ConfigHandler
    config: Config
    event_sdk: EventSDK
    optics: OpticsBuilder
    driver: Any
    template_resolver: "SessionTemplateResolver"
    request_template_overrides: Dict[str, str] = field(default_factory=dict)
    inline_templates: Dict[str, str] = field(default_factory=dict)
    event_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    keyword_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    active_streams: int = 0
    busy_count: int = 0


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


class Session:
    """Represents a single execution session combining durable SessionState with live SessionRuntime."""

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
        reattach_params: Optional[Dict[str, Any]] = None,
        strict_attach: bool = False,
        inline_templates_b64: Optional[Dict[str, str]] = None,
        state: Optional[SessionState] = None,
    ):
        self.session_id = session_id
        self._sync_callback: Optional[Callable[[SessionState], None]] = None
        self._session_dir: str = tempfile.mkdtemp(prefix="optics_session_")
        try:
            self._open(
                config,
                test_cases,
                modules,
                elements,
                apis,
                templates,
                error_definitions,
                reattach_params=reattach_params,
                strict_attach=strict_attach,
                inline_templates_b64=inline_templates_b64,
                state=state,
            )
        except BaseException:
            _release(session_id, self._session_dir)
            raise

    def _open(
        self,
        config: Config,
        test_cases: Optional[TestCaseNode],
        modules: Optional[ModuleData],
        elements: Optional[ElementData],
        apis: Optional[ApiData],
        templates: Optional[TemplateData],
        error_definitions: Optional[ErrorDefinitions],
        *,
        reattach_params: Optional[Dict[str, Any]] = None,
        strict_attach: bool = False,
        inline_templates_b64: Optional[Dict[str, str]] = None,
        state: Optional[SessionState] = None,
    ) -> None:
        config_copy = config.model_copy(deep=True)
        if config_copy.remote_caller:
            # A remote caller must not choose where the server writes, so its outputs die with the session.
            config_copy.execution_output_path = os.path.join(self._session_dir, "output")
            os.makedirs(config_copy.execution_output_path, exist_ok=True)
        self.config_handler = ConfigHandler(config_copy)
        self.config = self.config_handler.config
        self.test_cases = test_cases
        self.modules = modules
        self.elements = elements
        self.apis = apis
        self.templates = templates
        self.error_definitions = error_definitions
        self.request_template_overrides: Dict[str, str] = {}
        self.inline_templates: Dict[str, str] = {}
        if inline_templates_b64:
            decoded_templates = _decode_inline_templates(inline_templates_b64)
            inline_dir = os.path.join(self._session_dir, "inline_templates")
            os.makedirs(inline_dir, exist_ok=True)
            for name, safe_name, raw in decoded_templates:
                target_path = os.path.join(inline_dir, safe_name)
                with open(target_path, "wb") as f:
                    f.write(raw)
                self.inline_templates[name] = target_path
        self._template_resolver = SessionTemplateResolver(self)

        enabled_driver_configs = _get_enabled_config_list(self.config, "driver_sources")
        enabled_element_configs = _get_enabled_config_list(self.config, "elements_sources")
        enabled_text_configs = _get_enabled_config_list(self.config, "text_detection")
        enabled_image_configs = _get_enabled_config_list(self.config, "image_detection")
        enabled_llm_configs = _get_enabled_config_list(self.config, "llm_models")

        self.event_sdk = EventSDK(self.config_handler)
        self.optics = OpticsBuilder(self)
        self.optics.add_driver(enabled_driver_configs)
        self.optics.add_element_source(enabled_element_configs)
        self.optics.add_text_detection(enabled_text_configs)
        self.optics.add_image_detection(
            enabled_image_configs, self.config.project_path or "", self._template_resolver
        )
        self.optics.add_llm(enabled_llm_configs)
        _maybe_setup_junit(config_copy, self.session_id, self.config.execution_output_path)

        if enabled_driver_configs:
            if reattach_params is not None or strict_attach:
                self.driver = self.optics.instantiate_driver(
                    reattach_params=reattach_params,
                    strict=strict_attach,
                )
            else:
                self.driver = self.optics.get_driver()
        else:
            self.driver = None
        self.event_queue = asyncio.Queue()
        self.keyword_lock = asyncio.Lock()

        self.runtime = SessionRuntime(
            session_dir=self._session_dir,
            config_handler=self.config_handler,
            config=self.config,
            event_sdk=self.event_sdk,
            optics=self.optics,
            driver=self.driver,
            template_resolver=self._template_resolver,
            request_template_overrides=self.request_template_overrides,
            inline_templates=self.inline_templates,
            event_queue=self.event_queue,
            keyword_lock=self.keyword_lock,
        )

        binding = resolve_driver_binding(self.config, self.driver)
        if state is not None:
            self.state = state.model_copy(deep=True)
            self.state.status = SessionStatus.ACTIVE
            self.state.driver_binding = binding
        else:
            self.state = SessionState(
                session_id=self.session_id,
                status=SessionStatus.ACTIVE,
                config=self.config.model_dump(),
                test_cases=test_cases,
                modules=modules,
                elements=elements,
                apis=apis,
                templates=templates,
                error_definitions=error_definitions,
                inline_templates_b64=dict(inline_templates_b64 or {}),
                driver_binding=binding,
            )

    @property
    def active_streams(self) -> int:
        return self.runtime.active_streams

    @active_streams.setter
    def active_streams(self, value: int) -> None:
        self.runtime.active_streams = value

    def begin_busy(self) -> None:
        self.runtime.busy_count += 1
        self.state.busy = True

    def end_busy(self) -> None:
        self.runtime.busy_count = max(0, self.runtime.busy_count - 1)
        self.state.busy = self.runtime.busy_count > 0

    def _pack_inline_templates_b64(self) -> Dict[str, str]:
        inline_b64: Dict[str, str] = {}
        total_bytes = 0
        for name, path in self.inline_templates.items():
            if os.path.isfile(path):
                with open(path, "rb") as f:
                    raw = f.read()
                total_bytes += len(raw)
                if total_bytes > MAX_INLINE_TEMPLATE_BYTES:
                    raise OpticsError(
                        Code.E0503,
                        message=f"Inline templates exceed {MAX_INLINE_TEMPLATE_BYTES} byte export limit.",
                    )
                inline_b64[name] = base64.b64encode(raw).decode("ascii")
        return inline_b64

    def sync_state(self) -> SessionState:
        self.runtime.config = self.config
        self.state.config = self.config.model_dump()
        self.state.test_cases = self.test_cases
        self.state.modules = self.modules
        self.state.elements = self.elements
        self.state.apis = self.apis
        self.state.templates = self.templates
        self.state.error_definitions = self.error_definitions
        self.state.inline_templates_b64 = self._pack_inline_templates_b64()
        self.state.driver_binding = resolve_driver_binding(self.config, self.driver)
        if self._sync_callback is not None:
            self._sync_callback(self.state)
        return self.state


class SessionManager(SessionHandler):
    """Manages sessions via a pluggable SessionStore and a disposable local runtime cache."""

    def __init__(
        self,
        store: Optional[SessionStore] = None,
        instance_id: Optional[str] = None,
        lease_ttl: float = 60.0,
    ):
        self.store: SessionStore = store or InMemorySessionStore()
        self.instance_id: str = instance_id or str(uuid.uuid4())
        self.lease_ttl: float = lease_ttl
        self._local_runtimes: Dict[str, Session] = {}

    @property
    def sessions(self) -> Dict[str, Session]:
        """Backward-compatible view of active local session runtimes."""
        return self._local_runtimes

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
        """Creates a new session with a unique ID and persists its SessionState."""
        session_id = str(uuid.uuid4())
        session = Session(
            session_id, config, test_cases, modules, elements, apis, templates, error_definitions
        )
        session._sync_callback = self.store.save_state
        session.state.owner_instance_id = self.instance_id
        self.store.save_state(session.state)
        self.store.acquire_lease(session_id, self.instance_id, self.lease_ttl)
        self._local_runtimes[session_id] = session
        return session_id

    def sync_state(self, session_id: str) -> Optional[SessionState]:
        """Sync live runtime state into SessionState and persist it to SessionStore."""
        session = self._local_runtimes.get(session_id)
        if session is None:
            return None
        session._sync_callback = self.store.save_state
        state = session.sync_state()
        self.store.renew_lease(session_id, self.instance_id, self.lease_ttl)
        return state.model_copy(deep=True)

    def _reconstruct_runtime(self, state: SessionState) -> Session:
        config = Config(**state.config)
        strict_attach = bool(state.driver_binding.migratable)
        if strict_attach and not state.driver_binding.reattach_params:
            raise OpticsError(
                Code.E0105,
                message=f"Session {state.session_id} is marked migratable but has no reattach parameters.",
            )
        reattach_params = state.driver_binding.reattach_params if state.driver_binding.migratable else None
        session = Session(
            state.session_id,
            config,
            state.test_cases,
            state.modules,
            state.elements,
            state.apis,
            state.templates,
            state.error_definitions,
            reattach_params=reattach_params,
            strict_attach=strict_attach,
            inline_templates_b64=state.inline_templates_b64 or None,
            state=state,
        )
        session._sync_callback = self.store.save_state
        session.state.owner_instance_id = self.instance_id
        session.state.status = SessionStatus.ACTIVE
        return session

    def get_or_rehydrate(self, session_id: str) -> Optional[Session]:
        """Return a live local Session, or reconstruct and reattach it from SessionStore."""
        if session_id in self._local_runtimes:
            return self._local_runtimes[session_id]
        state = self.store.get_state(session_id)
        if state is None or state.status == SessionStatus.TERMINATED:
            return None
        if not self.store.acquire_lease(session_id, self.instance_id, self.lease_ttl):
            raise SessionOwnedElsewhere(session_id)
        try:
            session = self._reconstruct_runtime(state)
            self.store.save_state(session.state)
        except BaseException:
            self.store.release_lease(session_id, self.instance_id)
            raise
        self._local_runtimes[session_id] = session
        return session

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves a session by ID, rehydrating from SessionStore if needed."""
        return self.get_or_rehydrate(session_id)

    def export_state(self, session_id: str) -> SessionState:
        """Export a portable, serializable SessionState snapshot for the given session."""
        synced = self.sync_state(session_id)
        if synced is not None:
            return synced

        state = self.store.get_state(session_id)
        if state is None:
            raise OpticsError(Code.E0601, message=f"Session {session_id} not found.")
        return state

    def create_session_from_state(self, state: SessionState) -> str:
        """Import a SessionState into the store and reconstruct its runtime on this instance."""
        _decode_inline_templates(state.inline_templates_b64)
        existing = self._local_runtimes.get(state.session_id)
        if existing is not None:
            if existing.state.busy or existing.active_streams > 0:
                raise OpticsError(
                    Code.E0601,
                    message=f"Cannot import over busy session {state.session_id}.",
                )
            self._local_runtimes.pop(state.session_id, None)
            preserve_backend = bool(
                existing.state.driver_binding.migratable or state.driver_binding.migratable
            )
            self._cleanup_local_runtime(existing, detach=preserve_backend)
            self.store.release_lease(state.session_id, self.instance_id)

        prior_state = self.store.get_state(state.session_id)
        imported = state.model_copy(deep=True)
        imported.owner_instance_id = self.instance_id
        imported.status = SessionStatus.DETACHED
        imported.busy = False
        self.store.save_state(imported)
        try:
            session = self.get_or_rehydrate(imported.session_id)
        except BaseException:
            if prior_state is None:
                self.store.delete_state(imported.session_id)
            else:
                self.store.save_state(prior_state)
            raise
        if session is None:
            raise OpticsError(Code.E0601, message=f"Failed to rehydrate imported session {imported.session_id}.")
        return session.session_id

    def _cleanup_local_runtime(self, session: Session, *, detach: bool) -> None:
        for driver in getattr(session.driver, "instances", [session.driver] if session.driver else []):
            try:
                if detach:
                    driver.detach()
                else:
                    driver.terminate()
            except Exception as e:
                internal_logger.warning("Failed to %s driver %s: %s", "detach" if detach else "terminate", driver, e)
        try:
            session.optics.close_element_sources()
        except Exception as e:
            internal_logger.warning("Failed to close the element sources: %s", e)
        session.inline_templates.clear()
        _release(session.session_id, getattr(session, "_session_dir", None))

    def detach_session(self, session_id: str) -> SessionState:
        """Detach local runtime without ending a migratable backend session, keeping state in store."""
        session = self._local_runtimes.get(session_id)
        if session is None:
            state = self.store.get_state(session_id)
            if state is None:
                raise OpticsError(Code.E0601, message=f"Session {session_id} not found.")
            if state.status == SessionStatus.ACTIVE and state.busy:
                raise OpticsError(Code.E0601, message=f"Cannot detach busy session {session_id}.")
            return state
        if session.state.busy or session.active_streams > 0:
            raise OpticsError(
                Code.E0601,
                message=f"Cannot detach busy session {session_id} (busy={session.state.busy}, active_streams={session.active_streams}).",
            )

        self.sync_state(session_id)
        self._local_runtimes.pop(session_id, None)
        self._cleanup_local_runtime(session, detach=True)
        session.state.status = SessionStatus.DETACHED
        session.state.owner_instance_id = None
        self.store.save_state(session.state)
        self.store.release_lease(session_id, self.instance_id)
        return session.state.model_copy(deep=True)

    def migrate_session(self, session_id: str) -> SessionState:
        """Prepare a migratable session for handoff to another instance via detach."""
        session = self._local_runtimes.get(session_id)
        if session is not None:
            binding = resolve_driver_binding(session.config, session.driver)
            session.state.driver_binding = binding
            if not binding.migratable:
                raise OpticsError(
                    Code.E0105,
                    message=f"Session {session_id} is sticky and does not support live migration.",
                )
        else:
            state = self.store.get_state(session_id)
            if state is None:
                raise OpticsError(Code.E0601, message=f"Session {session_id} not found.")
            if not state.driver_binding.migratable:
                raise OpticsError(
                    Code.E0105,
                    message=f"Session {session_id} is sticky and does not support live migration.",
                )
        return self.detach_session(session_id)

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session and cleans up resources and stored state."""
        session: Optional[Session] = self._local_runtimes.pop(session_id, None)
        if session is not None:
            self._cleanup_local_runtime(session, detach=False)
        else:
            state = self.store.get_state(session_id)
            if (
                state is not None
                and state.status == SessionStatus.DETACHED
                and state.driver_binding.migratable
                and state.driver_binding.reattach_params
            ):
                try:
                    reconstructed = self._reconstruct_runtime(state)
                    self._cleanup_local_runtime(reconstructed, detach=False)
                except Exception as e:
                    internal_logger.warning("Failed to terminate detached driver session %s: %s", session_id, e)
                    _release(session_id, None)
            else:
                _release(session_id, None)
        self.store.release_lease(session_id, self.instance_id)
        self.store.delete_state(session_id)

    def terminate_all(self) -> None:
        """Terminates every session; one session failing to close does not spare the rest."""
        for session_id in list(self._local_runtimes):
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)
