import shutil
import os
import tempfile
import uuid
import asyncio
import base64
import time
from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass, field
from threading import RLock
from typing import Dict, Optional
from pathlib import Path
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.models import (
    ApiData, DriverBinding, ElementData, ErrorDefinitions, ModuleData,
    SessionState, SessionStatus, TemplateData, TestCaseNode,
)
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger, reconfigure_logging


# Maximum combined base64 length in a portable template bundle.
MAX_INLINE_TEMPLATE_BYTES = 10 * 1024 * 1024
LEASE_TTL_SECONDS = 60.0
SESSION_OWNED_ELSEWHERE = "Session is owned by another instance"


class SessionMigrationError(Exception):
    """The requested ownership transition cannot be performed."""


class SessionStore(ABC):
    @abstractmethod
    def put_state(self, state: SessionState) -> None: ...

    @abstractmethod
    def get_state(self, sid: str) -> SessionState | None: ...

    @abstractmethod
    def delete_state(self, sid: str) -> None: ...

    @abstractmethod
    def list_states(self) -> Iterable[SessionState]: ...

    @abstractmethod
    def acquire_lease(self, sid: str, instance_id: str, ttl: float) -> bool: ...

    @abstractmethod
    def renew_lease(self, sid: str, instance_id: str, ttl: float) -> bool: ...

    @abstractmethod
    def release_lease(self, sid: str, instance_id: str) -> None: ...


class InMemorySessionStore(SessionStore):
    """Process-local snapshots. Layer 1 grants every lease."""

    def __init__(self) -> None:
        self._states: dict[str, SessionState] = {}
        self._lock = RLock()

    def put_state(self, state: SessionState) -> None:
        with self._lock:
            self._states[str(state.session_id)] = state.model_copy(deep=True)

    def get_state(self, sid: str) -> SessionState | None:
        with self._lock:
            state = self._states.get(sid)
            return state.model_copy(deep=True) if state else None

    def delete_state(self, sid: str) -> None:
        with self._lock:
            self._states.pop(sid, None)

    def list_states(self) -> Iterable[SessionState]:
        with self._lock:
            return [state.model_copy(deep=True) for state in self._states.values()]

    def acquire_lease(self, sid: str, instance_id: str, ttl: float) -> bool:
        return True

    def renew_lease(self, sid: str, instance_id: str, ttl: float) -> bool:
        return True

    def release_lease(self, sid: str, instance_id: str) -> None:
        pass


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


def resolve_driver_binding(config: Config) -> DriverBinding | None:
    """Resolve the configured driver endpoint before constructing the runtime."""
    drivers = _get_enabled_config_list(config, "driver_sources")
    if not drivers:
        return None
    name, details = next(iter(drivers[0].items()))
    return DriverBinding(
        driver_type=name, endpoint=details.get("url") or "",
        capabilities=details.get("capabilities", {}),
    )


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


@dataclass
class SessionRuntime:
    session_dir: str
    event_sdk: EventSDK = field(init=False)
    optics: OpticsBuilder = field(init=False)
    driver: InstanceFallback[DriverInterface] | None = None
    event_queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    keyword_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    inline_templates: dict[str, str] = field(default_factory=dict)
    request_template_overrides: dict[str, str] = field(default_factory=dict)
    pending_operations: int = 0
    open_streams: int = 0


class Session:
    """Represents a single execution session with config and optics."""

    def __init__(self, session_id: str, config: Config,
                 test_cases: Optional[TestCaseNode],
                 modules: Optional[ModuleData],
                 elements: Optional[ElementData],
                 apis: Optional[ApiData],
                 templates: Optional[TemplateData] = None,
                 error_definitions: Optional[ErrorDefinitions] = None,
                 *, state: SessionState | None = None, reattaching: bool = False):
        self.session_id = session_id
        now = time.time()
        self.state = state if state is not None else SessionState(
            session_id=session_id, config=config.model_dump(mode="json"), apis=apis,
            modules=modules, elements=elements, driver_binding=resolve_driver_binding(config),
            created_at=now, updated_at=now,
        )
        self.runtime = SessionRuntime(tempfile.mkdtemp(prefix="optics_session_"))
        try:
            if reattaching:
                self._restore_templates()
            binding = self.state.driver_binding if reattaching else None
            self._open(config, test_cases, modules, elements, apis, templates, error_definitions, binding)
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
              binding: DriverBinding | None) -> None:
        if config.remote_caller:
            # A remote caller must not choose where the server writes, so its outputs die with the session.
            config.execution_output_path = os.path.join(self._session_dir, "output")
            os.makedirs(config.execution_output_path)
        self.config_handler = ConfigHandler(config)
        self.config = self.config_handler.config
        self.test_cases = test_cases
        self.modules = modules
        self.elements = elements
        self.apis = apis
        self.templates = templates
        self.error_definitions = error_definitions
        self._template_resolver = SessionTemplateResolver(self)

        enabled_driver_configs = _get_enabled_config_list(self.config, "driver_sources")
        enabled_element_configs = _get_enabled_config_list(self.config, "elements_sources")
        enabled_text_configs = _get_enabled_config_list(self.config, "text_detection")
        enabled_image_configs = _get_enabled_config_list(self.config, "image_detection")
        enabled_llm_configs = _get_enabled_config_list(self.config, "llm_models")

        self.runtime.event_sdk = EventSDK(self.config_handler)
        self.runtime.optics = OpticsBuilder(self, binding=binding)
        if self.state.driver_binding and self.state.driver_binding.endpoint:
            enabled_driver_configs[0][self.state.driver_binding.driver_type]["url"] = self.state.driver_binding.endpoint
        self.optics.add_driver(enabled_driver_configs)
        self.optics.add_element_source(enabled_element_configs)
        self.optics.add_text_detection(enabled_text_configs)
        self.optics.add_image_detection(
            enabled_image_configs, self.config.project_path or "", self._template_resolver
        )
        self.optics.add_llm(enabled_llm_configs)
        _maybe_setup_junit(config, self.session_id, self.config.execution_output_path)

        self.runtime.driver = self.optics.get_driver() if enabled_driver_configs else None

    def _restore_templates(self) -> None:
        for i, (name, encoded) in enumerate(self.state.inline_templates.items()):
            path = Path(self._session_dir) / f"restored-{i}.png"
            path.write_bytes(base64.b64decode(encoded, validate=True))
            self.inline_templates[name] = str(path)

    @property
    def _session_dir(self) -> str:
        return self.runtime.session_dir

    @property
    def driver(self) -> InstanceFallback[DriverInterface] | None:
        return self.runtime.driver

    @property
    def optics(self) -> OpticsBuilder:
        return self.runtime.optics

    @property
    def event_sdk(self) -> EventSDK:
        return self.runtime.event_sdk

    @property
    def event_queue(self) -> asyncio.Queue:
        return self.runtime.event_queue

    @property
    def keyword_lock(self) -> asyncio.Lock:
        return self.runtime.keyword_lock

    @property
    def inline_templates(self) -> dict[str, str]:
        return self.runtime.inline_templates

    @property
    def request_template_overrides(self) -> dict[str, str]:
        return self.runtime.request_template_overrides

    def snapshot(self) -> SessionState:
        config = self.config.model_dump(mode="json")
        for field_name in ("execution_output_path", "json_path", "log_path", "project_path", "event_attributes_json"):
            config.pop(field_name, None)
        return self.state.model_copy(update={
            "config": config, "apis": self.apis, "modules": self.modules,
            "elements": self.elements,
            "element_secrets": self.elements.secrets if self.elements is not None else set(),
            "busy": bool(self.runtime.pending_operations or self.keyword_lock.locked() or self.runtime.open_streams),
            "updated_at": time.time(),
        }).model_copy(deep=True)

    def refresh_driver_binding(self) -> None:
        binding = self.state.driver_binding
        drivers = self.driver.instances if self.driver is not None else []
        if binding is None or len(drivers) != 1 or not drivers[0].supports_session_migration:
            return
        params = drivers[0].get_reattach_params()
        self.state.driver_binding = binding.model_copy(update={
            **params, "reattach_handle": params.get("reattach_handle"),
            "migratable": bool(params.get("reattach_handle") and params.get("endpoint")),
        })


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution."""

    def __init__(self, store: SessionStore | None = None):
        self.store = store if store is not None else InMemorySessionStore()
        self.instance_id = str(uuid.uuid4())
        self._lock = RLock()
        self.sessions: Dict[str, Session] = {}

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None) -> str:
        """Creates a new session with a unique ID."""
        session_id = str(uuid.uuid4())
        self._acquire(session_id)
        try:
            session = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
            with self._lock:
                self._activate(session)
        except BaseException:
            self.store.release_lease(session_id, self.instance_id)
            raise
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves a session by ID, or None if not found."""
        return self.sessions.get(session_id)

    def _acquire(self, sid: str) -> None:
        if not self.store.acquire_lease(sid, self.instance_id, LEASE_TTL_SECONDS):
            raise SessionMigrationError(SESSION_OWNED_ELSEWHERE)

    def _activate(self, session: Session) -> None:
        session.state.status = SessionStatus.ACTIVE
        session.state.owner_instance_id = self.instance_id
        session.state.lease_expires_at = time.time() + LEASE_TTL_SECONDS
        self.store.put_state(session.snapshot())
        self.sessions[session.session_id] = session

    def checkpoint(self, sid: str) -> None:
        with self._lock:
            session = self.sessions.get(sid)
            if session is not None and not session.runtime.pending_operations and not session.keyword_lock.locked():
                session.refresh_driver_binding()
                self.store.put_state(session.snapshot())

    def get_or_rehydrate(self, sid: str) -> Session | None:
        with self._lock:
            session = self.get_session(sid)
            if session is not None:
                if not self.store.renew_lease(sid, self.instance_id, LEASE_TTL_SECONDS):
                    raise SessionMigrationError("Session lease could not be renewed")
                return session
            state = self.store.get_state(sid)
            if state is None:
                return None
            if state.status in (SessionStatus.CREATING, SessionStatus.TERMINATED):
                raise SessionMigrationError("Session is unavailable")
            return self._rehydrate(state)

    def _rehydrate(self, state: SessionState) -> Session:
        sid = str(state.session_id)
        binding = state.driver_binding
        if (state.busy or not binding or not binding.migratable
                or not binding.endpoint or not binding.reattach_handle):
            raise SessionMigrationError("Session has no idle, reattachable driver binding")
        config = Config.model_validate(state.config)
        configured = resolve_driver_binding(config)
        if configured is None or configured.driver_type != binding.driver_type:
            raise SessionMigrationError("Driver binding does not match the session configuration")
        if sum(len(item) for item in _get_enabled_config_list(config, "driver_sources")) != 1:
            raise SessionMigrationError("Migration requires a single driver")
        if sum(map(len, state.inline_templates.values())) > MAX_INLINE_TEMPLATE_BYTES:
            raise SessionMigrationError("Inline templates exceed the 10 MiB base64 limit")
        self._acquire(sid)
        try:
            if state.elements is not None:
                state.elements.secrets = state.element_secrets
            session = Session(
                sid, config, None, state.modules, state.elements, state.apis,
                state=state, reattaching=True,
            )
            reconfigure_logging(session.config)
            self._activate(session)
        except BaseException:
            self.store.release_lease(sid, self.instance_id)
            raise
        return session

    def create_session_from_state(self, state: SessionState) -> Session:
        sid = str(state.session_id)
        with self._lock:
            current = self.store.get_state(sid)
            if state.status != SessionStatus.DETACHED or state.busy:
                raise SessionMigrationError("Import requires an idle, detached session snapshot")
            if sid in self.sessions or (current and current.status != SessionStatus.DETACHED):
                raise SessionMigrationError("Session ID is already active")
            if current and current.driver_binding != state.driver_binding:
                raise SessionMigrationError("Imported binding does not match the detached session")
            return self._rehydrate((current or state).model_copy(deep=True))

    @staticmethod
    def _portable_state(session: Session) -> SessionState:
        runtime = session.runtime
        if runtime.pending_operations or runtime.keyword_lock.locked() or runtime.open_streams:
            raise SessionMigrationError("Session is busy or has an open stream")
        if session.test_cases is not None or session.error_definitions is not None:
            raise SessionMigrationError("Migration is available for interactive sessions")
        session.refresh_driver_binding()
        binding = session.state.driver_binding
        if not binding or not binding.migratable:
            raise SessionMigrationError("Migration requires a single driver with a reattachable backend session")
        state = session.snapshot()
        state.inline_templates = _export_templates(session)
        state.status = SessionStatus.DETACHED
        state.owner_instance_id = None
        state.lease_expires_at = None
        return state

    def export_state(self, sid: str) -> SessionState | None:
        with self._lock:
            session = self.get_session(sid)
            if session is not None:
                return self._portable_state(session)
            state = self.store.get_state(sid)
            if state and state.status != SessionStatus.DETACHED:
                raise SessionMigrationError(SESSION_OWNED_ELSEWHERE)
            return state

    def detach(self, sid: str) -> SessionState | None:
        with self._lock:
            session = self.get_session(sid)
            if session is None:
                state = self.store.get_state(sid)
                if state and state.status != SessionStatus.DETACHED:
                    raise SessionMigrationError(SESSION_OWNED_ELSEWHERE)
                return state
            state = self._portable_state(session)
            session.driver.instances[0].detach()
            self.sessions.pop(sid)
            self.store.put_state(state)
            try:
                _close_runtime(session)
            finally:
                self.store.release_lease(sid, self.instance_id)
            return state

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session and cleans up resources."""
        with self._lock:
            session = self.get_or_rehydrate(session_id)
            if session is None:
                return
            self.sessions.pop(session_id)
            # Every fallback driver, not just the first that answers: a later one may have a browser open.
            for driver in getattr(session.driver, "instances", [session.driver] if session.driver else []):
                try:
                    driver.terminate()
                except Exception as e:
                    internal_logger.warning("Failed to terminate driver %s: %s", driver, e)
            try:
                _close_runtime(session)
            finally:
                self.store.delete_state(session_id)
                self.store.release_lease(session_id, self.instance_id)

    def terminate_all(self) -> None:
        """Terminates every session; one session failing to close does not spare the rest."""
        for session_id in list(self.sessions):
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)


def _close_runtime(session: Session) -> None:
    try:
        session.optics.close_element_sources()
    except Exception as exc:
        internal_logger.warning("Failed to close the element sources: %s", exc)
    session.inline_templates.clear()
    _release(session.session_id, session._session_dir)


def _export_templates(session: Session) -> dict[str, str]:
    paths = dict(session.templates.templates) if session.templates else {}
    paths.update(session.inline_templates)
    remaining = MAX_INLINE_TEMPLATE_BYTES
    bundle = {}
    for name, path in paths.items():
        limit = (remaining // 4) * 3
        try:
            with Path(path).open("rb") as stream:
                raw = stream.read(limit + 1)
        except OSError as exc:
            raise SessionMigrationError("Could not read a session template") from exc
        if len(raw) > limit:
            raise SessionMigrationError("Inline templates exceed the 10 MiB base64 limit")
        bundle[name] = base64.b64encode(raw).decode("ascii")
        remaining -= len(bundle[name])
    return bundle
