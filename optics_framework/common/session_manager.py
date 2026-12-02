import shutil
import os
import tempfile
import uuid
import threading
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

ENV_MAX_SESSIONS = "OPTICS_MAX_SESSIONS"
ENV_MAX_SESSIONS_PER_CALLER = "OPTICS_MAX_SESSIONS_PER_CALLER"


def _get_session_limit(env_name: str) -> Optional[int]:
    """Read a session limit from the environment; None means unlimited."""
    value = os.getenv(env_name)

    if value is None or not value.strip():
        return None

    try:
        limit = int(value)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a non-negative integer") from exc

    if limit < 0:
        raise ValueError(f"{env_name} must be a non-negative integer")

    return limit

def validate_session_limits() -> None:
    """Validate configured session limits during server startup."""
    _get_session_limit(ENV_MAX_SESSIONS)
    _get_session_limit(ENV_MAX_SESSIONS_PER_CALLER)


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

class SessionLimitError(Exception):
    """Raised when a session creation limit has been reached."""

class SessionHandler(ABC):
    """Abstract interface for session management."""
    @abstractmethod
    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None,
                       owner_id: Optional[str] = None) -> str:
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
    """Represents a single execution session with config and optics."""

    def __init__(self, session_id: str, config: Config,
                test_cases: Optional[TestCaseNode],
                modules: Optional[ModuleData],
                elements: Optional[ElementData],
                apis: Optional[ApiData],
                templates: Optional[TemplateData] = None,
                error_definitions: Optional[ErrorDefinitions] = None,
                owner_id: Optional[str] = None):
        self.session_id = session_id
        self.owner_id = owner_id
        self._session_dir: str = tempfile.mkdtemp(prefix="optics_session_")
        try:
            self._open(config, test_cases, modules, elements, apis, templates, error_definitions)
        except BaseException:
            _release(session_id, self._session_dir)
            raise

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
        self._creation_lock = threading.Lock()

    def create_session(
        self,
        config: Config,
        test_cases: Optional[TestCaseNode],
        modules: Optional[ModuleData],
        elements: Optional[ElementData],
        apis: Optional[ApiData],
        templates: Optional[TemplateData] = None,
        error_definitions: Optional[ErrorDefinitions] = None,
        owner_id: Optional[str] = None,
    ) -> str:
        """Creates a new session with a unique ID, enforcing configured limits."""
        with self._creation_lock:
            with self._lock:
                max_sessions = _get_session_limit(ENV_MAX_SESSIONS)
                max_sessions_per_caller = _get_session_limit(
                    ENV_MAX_SESSIONS_PER_CALLER
                )

                if max_sessions is not None and len(self.sessions) >= max_sessions:
                    raise SessionLimitError(
                        "The maximum number of concurrent sessions has been reached."
                    )

                if owner_id is not None and max_sessions_per_caller is not None:
                    caller_sessions = sum(
                        session.owner_id == owner_id
                        for session in self.sessions.values()
                    )

                    if caller_sessions >= max_sessions_per_caller:
                        raise SessionLimitError(
                            f"Caller '{owner_id}' has reached its concurrent session limit."
                        )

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
                owner_id=owner_id,
            )

            with self._lock:
                self.sessions[session_id] = session

            return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves a session by ID, or None if not found."""
        with self._lock:
            return self.sessions.get(session_id)

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session and cleans up resources."""
        with self._lock:
            session: Session | None = self.sessions.pop(session_id, None)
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

    def terminate_all(self) -> None:
        """Terminates every session; one session failing to close does not spare the rest."""
        with self._creation_lock:
            with self._lock:
                session_ids = list(self.sessions)

            for session_id in session_ids:
                try:
                    self.terminate_session(session_id)
                except Exception as e:
                    internal_logger.warning(
                        f"Failed to terminate session {session_id}: {e}"
                    )