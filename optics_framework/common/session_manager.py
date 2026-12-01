import asyncio
import base64
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import tempfile
import time
from typing import Any, Dict, Optional
import uuid
from abc import ABC, abstractmethod

from optics_framework.common.Junit_eventhandler import cleanup_junit, setup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.image_decode import image_size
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
from optics_framework.common.session_store import (
    InMemorySessionStore,
    SessionBusyError,
    SessionNotMigratableError,
    SessionOwnedElsewhere,
    SessionStore,
    default_instance_id,
    default_lease_ttl_s,
)

MAX_EXPORT_INLINE_TEMPLATE_BYTES = 10 * 1024 * 1024
_SERVER_COMPUTED_CONFIG_PATHS = ("execution_output_path", "log_path", "json_path", "event_attributes_json")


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


def resolve_driver_binding(config: Config, binding: Optional[DriverBinding] = None) -> list[dict[str, Any]]:
    """Layer-3 endpoint resolution seam: reads enabled drivers and pins a reattached DriverBinding when given."""
    enabled = _get_enabled_config_list(config, "driver_sources")
    if binding is None:
        return enabled
    matched = False
    for entry in enabled:
        if binding.driver_type not in entry:
            continue
        details = dict(entry[binding.driver_type] or {})
        details["enabled"] = True
        if binding.endpoint:
            details["url"] = binding.endpoint
        if binding.capabilities:
            details["capabilities"] = {**binding.capabilities, **(details.get("capabilities") or {})}
        entry[binding.driver_type] = details
        matched = True
    if not matched:
        enabled.append({
            binding.driver_type: {
                "enabled": True,
                "url": binding.endpoint,
                "capabilities": dict(binding.capabilities),
            }
        })
    return enabled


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


def _safe_template_stem(name: str) -> str:
    if "/" in name or "\\" in name or ".." in name:
        raise OpticsError(Code.E0503, message="Template name must not contain path segments (/, \\, ..).")
    stem = re.sub(r"[^a-zA-Z0-9_.-]", "_", name).strip("._")
    if not stem or stem in (".", "..") or len(stem) > 200:
        raise OpticsError(Code.E0503, message=f"Template name '{name}' is invalid or too long.")
    return stem


def _decode_inline_image(value: str) -> bytes:
    text = value.strip()
    if text.startswith("data:"):
        idx = text.find(";base64,")
        if idx != -1:
            text = text[idx + len(";base64,"):]
    try:
        raw = base64.b64decode(text, validate=True)
    except ValueError as exc:
        raise OpticsError(Code.E0304, message=f"Invalid base64 template image: {exc}") from exc
    image_size(raw)
    return raw


def _encode_inline_templates(
    inline_paths: Dict[str, str], max_bytes: int = MAX_EXPORT_INLINE_TEMPLATE_BYTES
) -> Dict[str, str]:
    encoded: Dict[str, str] = {}
    total_bytes = 0
    for name, path in inline_paths.items():
        try:
            raw = Path(path).read_bytes()
        except OSError as exc:
            raise OpticsError(Code.X0502, message=f"Could not read template '{name}': {exc}") from exc
        total_bytes += len(raw)
        if total_bytes > max_bytes:
            raise OpticsError(
                Code.E0503,
                message=f"Inline templates exceed {max_bytes} bytes export limit.",
            )
        encoded[name] = base64.b64encode(raw).decode("ascii")
    return encoded


def _materialize_inline_templates(
    inline_b64: Dict[str, str], target_dir: str, max_bytes: int = MAX_EXPORT_INLINE_TEMPLATE_BYTES
) -> Dict[str, str]:
    if not inline_b64:
        return {}
    os.makedirs(target_dir, exist_ok=True)
    materialized: Dict[str, str] = {}
    total_bytes = 0
    for name, value in inline_b64.items():
        stem = _safe_template_stem(name)
        raw = _decode_inline_image(value)
        total_bytes += len(raw)
        if total_bytes > max_bytes:
            raise OpticsError(
                Code.E0503,
                message=f"Inline templates exceed {max_bytes} bytes import limit.",
            )
        path = os.path.join(target_dir, f"{stem}.png")
        with open(path, "wb") as handle:
            handle.write(raw)
        materialized[name] = path
    return materialized


def _is_under_dir(path_str: Optional[str], root_dir: Optional[str]) -> bool:
    if not path_str or not root_dir:
        return False
    try:
        return Path(path_str).resolve().is_relative_to(Path(root_dir).resolve())
    except OSError:
        return False


def _serializable_config_dict(config: Config, session_dir: Optional[str] = None) -> Dict[str, Any]:
    data = config.model_dump(mode="json")
    for field_name in _SERVER_COMPUTED_CONFIG_PATHS:
        if config.remote_caller or _is_under_dir(data.get(field_name), session_dir):
            data[field_name] = None
    if config.remote_caller:
        data["project_path"] = None
    return data


@dataclass
class SessionRuntime:
    """Process-local handles owned by a live Session instance."""

    session_dir: str
    config_handler: ConfigHandler
    optics: OpticsBuilder
    event_sdk: EventSDK
    driver: Optional[Any]
    event_queue: asyncio.Queue
    keyword_lock: asyncio.Lock
    request_template_overrides: Dict[str, str] = field(default_factory=dict)
    inline_templates: Dict[str, str] = field(default_factory=dict)
    active_streams: int = 0
    in_flight_actions: int = 0


class SessionHandler(ABC):
    """Abstract interface for session management."""

    @abstractmethod
    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None) -> str:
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
    """Represents a single execution session split into durable state and process-local runtime."""

    def __init__(self, session_id: str, config: Config,
                 test_cases: Optional[TestCaseNode],
                 modules: Optional[ModuleData],
                 elements: Optional[ElementData],
                 apis: Optional[ApiData],
                 templates: Optional[TemplateData] = None,
                 error_definitions: Optional[ErrorDefinitions] = None,
                 *,
                 state: Optional[SessionState] = None,
                 driver_binding: Optional[DriverBinding] = None,
                 strict_reattach: bool = False):
        self.session_id = session_id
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
                state=state,
                driver_binding=driver_binding,
                strict_reattach=strict_reattach,
            )
        except BaseException:
            _release(session_id, self._session_dir)
            raise

    def _open(self, config: Config,
              test_cases: Optional[TestCaseNode],
              modules: Optional[ModuleData],
              elements: Optional[ElementData],
              apis: Optional[ApiData],
              templates: Optional[TemplateData],
              error_definitions: Optional[ErrorDefinitions],
              *,
              state: Optional[SessionState] = None,
              driver_binding: Optional[DriverBinding] = None,
              strict_reattach: bool = False) -> None:
        if config.remote_caller:
            # A remote caller must not choose where the server writes, so its outputs die with the session.
            config.execution_output_path = os.path.join(self._session_dir, "output")
            os.makedirs(config.execution_output_path)
        self.config_handler = ConfigHandler(config)
        self.config = self.config_handler.config
        self.test_cases = test_cases
        self.modules = modules
        self.elements = elements if elements is not None else ElementData()
        self.apis = apis
        self.templates = templates
        self.error_definitions = error_definitions
        self.request_template_overrides: Dict[str, str] = {}
        self.inline_templates: Dict[str, str] = _materialize_inline_templates(
            state.inline_templates, self._session_dir
        ) if state and state.inline_templates else {}
        self._template_resolver = SessionTemplateResolver(self)

        enabled_driver_configs = resolve_driver_binding(self.config, driver_binding)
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
        if strict_reattach:
            get_event_manager_registry().remove_session(self.session_id)
        _maybe_setup_junit(config, self.session_id, self.config.execution_output_path)

        self.driver = self.optics.get_driver() if enabled_driver_configs else None
        if driver_binding is not None and strict_reattach and self.driver is not None:
            self._reattach_driver(driver_binding)

        self.event_queue = asyncio.Queue()
        self.keyword_lock = asyncio.Lock()
        self.runtime = SessionRuntime(
            session_dir=self._session_dir,
            config_handler=self.config_handler,
            optics=self.optics,
            event_sdk=self.event_sdk,
            driver=self.driver,
            event_queue=self.event_queue,
            keyword_lock=self.keyword_lock,
            request_template_overrides=self.request_template_overrides,
            inline_templates=self.inline_templates,
        )
        self.state = state.model_copy(deep=True) if state is not None else self.snapshot_state(status=SessionStatus.ACTIVE)

    def _reattach_driver(self, binding: DriverBinding) -> None:
        candidates = getattr(self.driver, "instances", [self.driver] if self.driver else [])
        target = next(
            (drv for drv in candidates if getattr(drv, "NAME", None) == binding.driver_type),
            getattr(self.driver, "active_instance", None),
        )
        if target is None:
            raise OpticsError(
                Code.E0102,
                message=f"Driver '{binding.driver_type}' is unavailable for session reattachment.",
            )
        if not getattr(target, "supports_session_migration", False):
            raise SessionNotMigratableError(self.session_id, binding.driver_type)
        target.reattach(binding.model_dump(), strict=True)
        if hasattr(self.driver, "current_instance"):
            self.driver.current_instance = target

    @property
    def is_busy(self) -> bool:
        return self.runtime.in_flight_actions > 0 or self.runtime.active_streams > 0

    def capture_driver_binding(self) -> Optional[DriverBinding]:
        """Extract the active driver's serializable endpoint/reattach binding, if a driver exists."""
        if self.driver is None:
            return None
        active = getattr(self.driver, "active_instance", self.driver)
        if active is None:
            return None
        can_migrate = getattr(active, "can_migrate_session", None)
        if callable(can_migrate) and can_migrate():
            params = active.get_reattach_params()
            return DriverBinding(migratable=True, **params)
        driver_type = str(getattr(active, "NAME", type(active).__name__.lower()))
        endpoint = (
            getattr(active, "appium_server_url", None)
            or getattr(active, "selenium_server_url", None)
            or (getattr(active, "config", None) or {}).get("url")
        )
        raw_caps = getattr(active, "capabilities", None) or (getattr(active, "config", None) or {}).get("capabilities")
        caps = dict(raw_caps) if isinstance(raw_caps, dict) else {}
        return DriverBinding(
            driver_type=driver_type,
            endpoint=str(endpoint) if endpoint else None,
            capabilities=caps,
            migratable=False,
        )

    def snapshot_state(
        self,
        *,
        status: Optional[SessionStatus] = None,
        owner_instance_id: Optional[str] = None,
        lease_expires_at: Optional[float] = None,
    ) -> SessionState:
        """Build a fresh serializable SessionState from the live runtime without mutating callers."""
        previous = getattr(self, "state", None)
        now = time.time()
        elements = dict(self.elements.elements) if isinstance(self.elements, ElementData) else {}
        secrets = sorted(self.elements.secrets) if isinstance(self.elements, ElementData) else []
        modules = dict(self.modules.modules) if isinstance(self.modules, ModuleData) else None
        apis = self.apis.model_copy(deep=True) if isinstance(self.apis, ApiData) else None
        metadata = dict(previous.metadata) if previous is not None else {}
        prev_status = previous.status if previous is not None else SessionStatus.ACTIVE
        prev_owner = previous.owner_instance_id if previous is not None else None
        prev_expiry = previous.lease_expires_at if previous is not None else None
        resolved_owner = owner_instance_id if owner_instance_id is not None else prev_owner
        resolved_expiry = lease_expires_at if lease_expires_at is not None else prev_expiry
        state = SessionState(
            session_id=self.session_id,
            config=_serializable_config_dict(self.config, self._session_dir),
            elements=elements,
            element_secrets=secrets,
            modules=modules,
            apis=apis,
            inline_templates=_encode_inline_templates(self.inline_templates),
            driver_binding=self.capture_driver_binding(),
            status=status or prev_status,
            owner_instance_id=resolved_owner,
            lease_expires_at=resolved_expiry,
            busy=self.is_busy,
            metadata=metadata,
            created_at=previous.created_at if previous is not None else now,
            updated_at=now,
        )
        self.state = state
        return state


def _dispose_runtime(session: Session, *, terminate_driver: bool) -> None:
    """Close local handles held by a Session; terminates or detaches drivers based on ``terminate_driver``."""
    for driver in getattr(session.driver, "instances", [session.driver] if session.driver else []):
        try:
            if terminate_driver:
                driver.terminate()
            else:
                driver.detach()
        except Exception as e:
            action = "terminate" if terminate_driver else "detach"
            internal_logger.warning("Failed to %s driver %s: %s", action, driver, e)
    try:
        session.optics.close_element_sources()
    except Exception as e:
        internal_logger.warning("Failed to close the element sources: %s", e)
    session.inline_templates.clear()
    _release(session.session_id, getattr(session, "_session_dir", None))


class SessionManager(SessionHandler):
    """Cache and rehydrator over a pluggable SessionStore."""

    def __init__(
        self,
        store: Optional[SessionStore] = None,
        instance_id: Optional[str] = None,
        lease_ttl_s: Optional[float] = None,
    ) -> None:
        self.store: SessionStore = store if store is not None else InMemorySessionStore()
        self.instance_id: str = instance_id or default_instance_id()
        self.lease_ttl_s: float = lease_ttl_s if lease_ttl_s is not None else default_lease_ttl_s()
        self._local_runtimes: Dict[str, Session] = {}

    @property
    def sessions(self) -> Dict[str, Session]:
        """Local live runtime cache exposed for backwards compatibility."""
        return self._local_runtimes

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None) -> str:
        """Creates a new session with a unique ID and records its durable state."""
        session_id = str(uuid.uuid4())
        session = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
        state = session.snapshot_state(status=SessionStatus.ACTIVE)
        self.store.put_state(state)
        self.store.acquire_lease(session_id, self.instance_id, self.lease_ttl_s)
        stored = self.store.get_state(session_id)
        if stored is not None:
            session.state = stored
        self._local_runtimes[session_id] = session
        return session_id

    def get_local_session(self, session_id: str) -> Optional[Session]:
        """Return the cached local runtime for ``session_id`` without triggering store rehydration."""
        return self._local_runtimes.get(session_id)

    def _refresh_local_session(self, session_id: str, local: Session) -> Optional[Session]:
        if not isinstance(local, Session):
            return local
        if self.store.renew_lease(session_id, self.instance_id, self.lease_ttl_s):
            return local
        state = self.store.get_state(session_id)
        if state is None or state.status == SessionStatus.TERMINATED:
            self._drop_stale_local(session_id, local)
            return None
        if state.owner_instance_id in (None, self.instance_id) and self.store.acquire_lease(
            session_id, self.instance_id, self.lease_ttl_s
        ):
            return local
        self._drop_stale_local(session_id, local)
        raise SessionOwnedElsewhere(session_id, state.owner_instance_id)

    def _drop_stale_local(self, session_id: str, local: Session) -> None:
        self._local_runtimes.pop(session_id, None)
        if hasattr(local, "optics") and hasattr(local, "inline_templates"):
            _dispose_runtime(local, terminate_driver=False)

    def _reconstruct_runtime(self, state: SessionState) -> Session:
        config = Config(**state.config)
        if config.remote_caller:
            config.execution_output_path = None
        elements = ElementData(elements={k: list(v) for k, v in state.elements.items()})
        elements.secrets.update(state.element_secrets)
        modules = ModuleData(modules=dict(state.modules)) if state.modules is not None else None
        apis = state.apis.model_copy(deep=True) if state.apis is not None else None
        return Session(
            state.session_id,
            config,
            test_cases=None,
            modules=modules,
            elements=elements,
            apis=apis,
            state=state,
            driver_binding=state.driver_binding,
            strict_reattach=True,
        )

    def _check_migratable_for_rehydrate(self, session_id: str, state: SessionState) -> None:
        if state.driver_binding is not None and not state.driver_binding.migratable:
            if state.owner_instance_id not in (None, self.instance_id):
                raise SessionOwnedElsewhere(session_id, state.owner_instance_id)
            raise SessionNotMigratableError(session_id, state.driver_binding.driver_type)

    def get_or_rehydrate(self, session_id: str) -> Optional[Session]:
        """Return a live Session, rehydrating and strictly reattaching from the store when needed."""
        local = self._local_runtimes.get(session_id)
        if local is not None:
            return self._refresh_local_session(session_id, local)

        state = self.store.get_state(session_id)
        if state is None or state.status == SessionStatus.TERMINATED:
            return None
        self._check_migratable_for_rehydrate(session_id, state)

        if not self.store.acquire_lease(session_id, self.instance_id, self.lease_ttl_s):
            current = self.store.get_state(session_id)
            if current is None or current.status == SessionStatus.TERMINATED:
                return None
            raise SessionOwnedElsewhere(session_id, current.owner_instance_id)

        try:
            session = self._reconstruct_runtime(state)
            leased = self.store.get_state(session_id)
            updated = session.snapshot_state(
                status=SessionStatus.ACTIVE,
                owner_instance_id=self.instance_id,
                lease_expires_at=leased.lease_expires_at if leased else None,
            )
            self.store.put_state(updated)
            self.store.renew_lease(session_id, self.instance_id, self.lease_ttl_s)
            latest = self.store.get_state(session_id)
            if latest is not None:
                session.state = latest
            self._local_runtimes[session_id] = session
            return session
        except BaseException:
            self.store.release_lease(session_id, self.instance_id)
            raise

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves or rehydrates a session by ID, or None if not found."""
        return self.get_or_rehydrate(session_id)

    def _verify_or_drop_stale_local(self, session_id: str, local: Session) -> Optional[SessionState]:
        stored = self.store.get_state(session_id)
        if (
            stored is None
            or stored.status == SessionStatus.TERMINATED
            or stored.owner_instance_id not in (None, self.instance_id)
        ):
            self._drop_stale_local(session_id, local)
            return None
        if self.store.renew_lease(session_id, self.instance_id, self.lease_ttl_s):
            return self.store.get_state(session_id) or stored
        current = self.store.get_state(session_id)
        if (
            current is None
            or current.status == SessionStatus.TERMINATED
            or current.owner_instance_id not in (None, self.instance_id)
            or not self.store.acquire_lease(session_id, self.instance_id, self.lease_ttl_s)
        ):
            self._drop_stale_local(session_id, local)
            return None
        return self.store.get_state(session_id) or current

    def sync_state(self, session_id: str) -> Optional[SessionState]:
        """Persist the latest serializable state for a locally cached Session."""
        local = self._local_runtimes.get(session_id)
        if local is None or not isinstance(local, Session):
            return None
        leased = self._verify_or_drop_stale_local(session_id, local)
        if leased is None:
            return None
        state = local.snapshot_state(
            status=SessionStatus.ACTIVE,
            owner_instance_id=self.instance_id,
            lease_expires_at=leased.lease_expires_at,
        )
        self.store.put_state(state)
        local.state = state
        return local.state

    def _detach_remote_state(self, session_id: str) -> SessionState:
        state = self.store.get_state(session_id)
        if state is None or state.status == SessionStatus.TERMINATED:
            raise OpticsError(Code.E0702, message=f"Session '{session_id}' not found.")
        if state.driver_binding is not None and not state.driver_binding.migratable:
            raise SessionNotMigratableError(session_id, state.driver_binding.driver_type)
        if state.status == SessionStatus.DETACHED and state.owner_instance_id is None:
            return state
        if state.busy:
            raise SessionBusyError(session_id)
        if state.owner_instance_id not in (None, self.instance_id) and not self.store.acquire_lease(
            session_id, self.instance_id, self.lease_ttl_s
        ):
            raise SessionOwnedElsewhere(session_id, state.owner_instance_id)
        state.status = SessionStatus.DETACHED
        state.owner_instance_id = None
        state.lease_expires_at = None
        state.busy = False
        state.updated_at = time.time()
        self.store.put_state(state)
        return state

    def _ensure_local_detach_ownership(self, session_id: str, local: Session) -> None:
        stored = self.store.get_state(session_id)
        if stored is None or stored.status == SessionStatus.TERMINATED:
            self._drop_stale_local(session_id, local)
            raise OpticsError(Code.E0702, message=f"Session '{session_id}' not found.")
        if stored.owner_instance_id not in (None, self.instance_id) and not self.store.acquire_lease(
            session_id, self.instance_id, self.lease_ttl_s
        ):
            self._drop_stale_local(session_id, local)
            raise SessionOwnedElsewhere(session_id, stored.owner_instance_id)

    def detach_session(self, session_id: str) -> SessionState:
        """Detach local runtime without ending the backend session so another instance can resume it."""
        local = self._local_runtimes.get(session_id)
        if local is None:
            return self._detach_remote_state(session_id)
        self._ensure_local_detach_ownership(session_id, local)
        if local.is_busy or local.keyword_lock.locked():
            raise SessionBusyError(session_id)
        binding = local.capture_driver_binding()
        if binding is not None and not binding.migratable:
            raise SessionNotMigratableError(session_id, binding.driver_type)
        snapshot = local.snapshot_state(status=SessionStatus.DETACHED)
        snapshot.owner_instance_id = None
        snapshot.lease_expires_at = None
        snapshot.busy = False
        self._local_runtimes.pop(session_id, None)
        _dispose_runtime(local, terminate_driver=False)
        self.store.put_state(snapshot)
        return snapshot

    def export_state(self, session_id: str) -> SessionState:
        """Return a portable serializable SessionState snapshot for ``session_id``."""
        synced = self.sync_state(session_id)
        if synced is not None:
            return synced.model_copy(deep=True)
        state = self.store.get_state(session_id)
        if state is None or state.status == SessionStatus.TERMINATED:
            raise OpticsError(Code.E0702, message=f"Session '{session_id}' not found.")
        return state

    def _prepare_import_slot(self, state: SessionState) -> Optional[SessionState]:
        if state.session_id in self._local_runtimes:
            raise SessionOwnedElsewhere(state.session_id, self.instance_id)
        existing = self.store.get_state(state.session_id)
        if existing is not None and existing.status != SessionStatus.TERMINATED and (
            existing.owner_instance_id not in (None, self.instance_id)
            and not self.store.acquire_lease(state.session_id, self.instance_id, self.lease_ttl_s)
        ):
            raise SessionOwnedElsewhere(state.session_id, existing.owner_instance_id)
        return existing

    def create_session_from_state(self, state: SessionState) -> Session:
        """Import a portable SessionState into this store and reattach strictly through get_or_rehydrate."""
        if state.status == SessionStatus.TERMINATED:
            raise OpticsError(Code.E0503, message="Cannot import a terminated session.")
        if state.driver_binding is not None and not state.driver_binding.migratable:
            raise SessionNotMigratableError(state.session_id, state.driver_binding.driver_type)
        existing = self._prepare_import_slot(state)

        imported = state.model_copy(deep=True)
        imported.status = SessionStatus.DETACHED
        imported.owner_instance_id = None
        imported.lease_expires_at = None
        imported.busy = False
        self.store.put_state(imported)
        try:
            session = self.get_or_rehydrate(imported.session_id)
            if session is None:
                raise OpticsError(Code.E0702, message=f"Failed to import session '{imported.session_id}'.")
            return session
        except BaseException:
            if existing is None:
                self.store.delete_state(imported.session_id)
            else:
                self.store.put_state(existing)
            raise

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session, ends its backend driver, and deletes its stored state."""
        session: Optional[Session] = self._local_runtimes.pop(session_id, None)
        if session:
            _dispose_runtime(session, terminate_driver=True)
        else:
            _release(session_id, None)
        self.store.delete_state(session_id)

    def terminate_all(self) -> None:
        """Terminates every local session; one session failing to close does not spare the rest."""
        for session_id in self._local_runtimes.copy():
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)

    def shutdown(self) -> None:
        """Graceful process shutdown: detach idle migratable sessions on persistent stores; terminate others."""
        if self.store.is_persistent:
            for session_id in self._local_runtimes.copy():
                self._detach_or_terminate_on_shutdown(session_id)
        else:
            self.terminate_all()
        self.store.close()

    def _detach_or_terminate_on_shutdown(self, session_id: str) -> None:
        local = self._local_runtimes.get(session_id)
        if local is None:
            return
        try:
            binding = local.capture_driver_binding()
            if not local.is_busy and not local.keyword_lock.locked() and (binding is None or binding.migratable):
                self.detach_session(session_id)
            else:
                self.terminate_session(session_id)
        except Exception as e:
            internal_logger.warning("Failed graceful detach for session %s on shutdown: %s", session_id, e)
            try:
                self.terminate_session(session_id)
            except Exception as term_err:
                internal_logger.warning("Failed fallback terminate for session %s: %s", session_id, term_err)
