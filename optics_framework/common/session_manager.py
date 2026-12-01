import shutil
import os
import tempfile
import threading
import time
import uuid
import asyncio
from abc import ABC, abstractmethod
from typing import Dict, Optional
from pathlib import Path
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.models import TestCaseNode, ElementData, ApiData, ModuleData, TemplateData, ErrorDefinitions
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger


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


class SessionLimitError(Exception):
    """Raised when creating a session would exceed a configured global or per-caller cap."""


class Session:
    """Represents a single execution session with config and optics."""

    def __init__(self, session_id: str, config: Config,
                 test_cases: Optional[TestCaseNode],
                 modules: Optional[ModuleData],
                 elements: Optional[ElementData],
                 apis: Optional[ApiData],
                 templates: Optional[TemplateData] = None,
                 error_definitions: Optional[ErrorDefinitions] = None,
                 owner: Optional[str] = None):
        self.session_id = session_id
        self.owner: Optional[str] = owner
        self.created_at: float = time.monotonic()
        self.last_active_at: float = self.created_at
        self._active_ops: int = 0
        self._activity_lock = threading.Lock()
        self._session_dir: str = tempfile.mkdtemp(prefix="optics_session_")
        try:
            self._open(config, test_cases, modules, elements, apis, templates, error_definitions)
        except BaseException:
            _release(session_id, self._session_dir)
            raise

    def touch(self) -> None:
        """Record activity on this session to refresh its idle TTL."""
        with self._activity_lock:
            self.last_active_at = time.monotonic()

    def begin_activity(self) -> None:
        """Mark an active operation or stream so idle reaping skips this session."""
        with self._activity_lock:
            self._active_ops += 1
            self.last_active_at = time.monotonic()

    def end_activity(self) -> None:
        """Finish an active operation or stream and refresh the idle timestamp."""
        with self._activity_lock:
            self._active_ops = max(0, self._active_ops - 1)
            self.last_active_at = time.monotonic()

    @property
    def is_busy(self) -> bool:
        """True while a keyword, stream, or session operation is actively using this session."""
        with self._activity_lock:
            return self._active_ops > 0 or self.keyword_lock.locked()

    def _open(self, config: Config,
              test_cases: Optional[TestCaseNode],
              modules: Optional[ModuleData],
              elements: Optional[ElementData],
              apis: Optional[ApiData],
              templates: Optional[TemplateData],
              error_definitions: Optional[ErrorDefinitions]) -> None:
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
        self.inline_templates: Dict[str, str] = {}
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
        _maybe_setup_junit(config, self.session_id, self.config.execution_output_path)

        self.driver = self.optics.get_driver() if enabled_driver_configs else None
        self.event_queue = asyncio.Queue()
        self.keyword_lock = asyncio.Lock()


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution."""

    def __init__(self):
        self.sessions: Dict[str, Session] = {}
        self._lock = threading.Lock()
        self._pending_owners: Dict[str, Optional[str]] = {}

    def reserve_session_slot(
        self,
        owner: Optional[str],
        max_global: Optional[int],
        max_per_caller: Optional[int],
    ) -> str:
        """Atomically check global and per-caller caps and reserve a pending slot."""
        with self._lock:
            if owner is not None and max_per_caller is not None:
                caller_count = sum(
                    1 for s in self.sessions.values() if getattr(s, "owner", None) == owner
                ) + sum(1 for pending in self._pending_owners.values() if pending == owner)
                if caller_count >= max_per_caller:
                    raise SessionLimitError(
                        f"Caller '{owner}' reached the maximum of {max_per_caller} active sessions"
                    )
            if max_global is not None:
                total_count = len(self.sessions) + len(self._pending_owners)
                if total_count >= max_global:
                    raise SessionLimitError(
                        f"Server reached the maximum of {max_global} active sessions"
                    )
            reservation_id = str(uuid.uuid4())
            self._pending_owners[reservation_id] = owner
            return reservation_id

    def release_session_slot(self, reservation_id: Optional[str]) -> None:
        """Release an unused session reservation after failed or cancelled creation."""
        if reservation_id is None:
            return
        with self._lock:
            self._pending_owners.pop(reservation_id, None)

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None,
                       owner: Optional[str] = None,
                       reservation_id: Optional[str] = None,
                       busy_on_create: bool = False) -> str:
        """Creates a new session with a unique ID."""
        session_id = str(uuid.uuid4())
        session = Session(
            session_id, config, test_cases, modules, elements, apis, templates, error_definitions, owner=owner
        )
        if busy_on_create:
            session.begin_activity()
        with self._lock:
            if reservation_id is not None:
                self._pending_owners.pop(reservation_id, None)
            self.sessions[session_id] = session
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves a session by ID, or None if not found."""
        with self._lock:
            return self.sessions.get(session_id)

    def list_sessions(self, owner: Optional[str] = None) -> list[Session]:
        """Return active sessions, optionally filtered to a single owner."""
        with self._lock:
            sessions = list(self.sessions.values())
        if owner is None:
            return sessions
        return [session for session in sessions if getattr(session, "owner", None) == owner]

    def count_sessions(self, owner: Optional[str] = None) -> int:
        """Return the number of active sessions, optionally filtered to a single owner."""
        return len(self.list_sessions(owner=owner))

    def reap_idle_sessions(self, ttl_seconds: float, now: Optional[float] = None) -> list[str]:
        """Terminate idle non-busy sessions older than ``ttl_seconds`` and return their IDs."""
        current = time.monotonic() if now is None else now
        with self._lock:
            expired_items = [
                (session_id, session)
                for session_id, session in self.sessions.items()
                if not getattr(session, "is_busy", False)
                and (last_active := getattr(session, "last_active_at", None)) is not None
                and (current - last_active) >= ttl_seconds
            ]
            for session_id, _ in expired_items:
                self.sessions.pop(session_id, None)
        for session_id, session in expired_items:
            try:
                self._cleanup_session(session_id, session)
            except Exception as e:
                internal_logger.warning("Failed to reap idle session %s: %s", session_id, e)
        return [session_id for session_id, _ in expired_items]

    @staticmethod
    def _cleanup_session(session_id: str, session: Optional[Session]) -> None:
        if session:
            # Every fallback driver, not just the first that answers: a later one may have a browser open.
            for driver in getattr(session.driver, "instances", [session.driver] if session.driver else []):
                try:
                    driver.terminate()
                except Exception as e:
                    internal_logger.warning("Failed to terminate driver %s: %s", driver, e)
            try:
                session.optics.close_element_sources()
            except Exception as e:
                internal_logger.warning("Failed to close the element sources: %s", e)
            session.inline_templates.clear()
        _release(session_id, getattr(session, "_session_dir", None))

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session and cleans up resources."""
        with self._lock:
            session: Session | None = self.sessions.pop(session_id, None)
        self._cleanup_session(session_id, session)

    def terminate_all(self) -> None:
        """Terminates every session; one session failing to close does not spare the rest."""
        with self._lock:
            session_ids = list(self.sessions)
        for session_id in session_ids:
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)
