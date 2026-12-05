import shutil
import os
import tempfile
import threading
import uuid
import asyncio
from collections.abc import Callable, Iterator
from optics_framework.common.driver_interface import DriverInterface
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


class Session:
    """Represents a single execution session with config and optics."""

    def __init__(self, session_id: str, config: Config,
                 test_cases: Optional[TestCaseNode],
                 modules: Optional[ModuleData],
                 elements: Optional[ElementData],
                 apis: Optional[ApiData],
                 templates: Optional[TemplateData] = None,
                 error_definitions: Optional[ErrorDefinitions] = None):
        self.session_id = session_id
        self._session_dir: str = tempfile.mkdtemp(prefix="optics_session_")
        try:
            self._open(config, test_cases, modules, elements, apis, templates, error_definitions)
        except BaseException:
            _release(session_id, self._session_dir)
            raise

    def _run_artifact_drivers(self) -> Iterator[tuple[DriverInterface, str]]:
        output_dir = self.config.execution_output_path
        if self.config.remote_caller or not output_dir or self.driver is None:
            return
        for driver in self.driver.instances:
            if isinstance(driver, DriverInterface):
                yield driver, output_dir

    async def start_run_artifacts(self, finalizers: list[Callable[[bool], list[Path]]]) -> None:
        for driver, output_dir in self._run_artifact_drivers():
            finish = await asyncio.to_thread(driver.start_run_artifacts, output_dir)
            if finish is not None:
                finalizers.append(finish)

    def start_run_artifacts_sync(self, finalizers: list[Callable[[bool], list[Path]]]) -> None:
        for driver, output_dir in self._run_artifact_drivers():
            finish = driver.start_run_artifacts(output_dir)
            if finish is not None:
                finalizers.append(finish)

    @staticmethod
    def _finish_driver_artifacts(finish: Callable[[bool], list[Path]], failed: bool) -> list[Path]:
        try:
            return finish(failed)
        except Exception as exc:
            internal_logger.warning("Could not finalize run artifacts: %s", exc)
            return []

    @staticmethod
    async def finish_run_artifacts(finalizers: list[Callable[[bool], list[Path]]], failed: bool) -> list[Path]:
        paths = []
        for finish in finalizers:
            paths.extend(await asyncio.to_thread(Session._finish_driver_artifacts, finish, failed))
        return paths

    @staticmethod
    def finish_run_artifacts_sync(finalizers: list[Callable[[bool], list[Path]]], failed: bool) -> list[Path]:
        paths = []
        for finish in finalizers:
            paths.extend(Session._finish_driver_artifacts(finish, failed))
        return paths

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
        self.elements = elements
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


class SessionLimitReached(Exception):
    """A new session would pass ``SessionManager.limit``."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"the limit of {limit} sessions is reached")
        self.limit = limit


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution."""

    def __init__(self, limit: int = 0):
        self.sessions: Dict[str, Session] = {}
        self.limit = limit  # 0 is no limit
        self._opening = 0
        self._ended = 0  # terminate_all calls, so a session that opened across one is ended too
        self._count_lock = threading.Lock()

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None) -> str:
        """Creates a new session with a unique ID; raises ``SessionLimitReached`` when ``limit`` sessions are open."""
        with self._count_lock:
            # sessions still opening hold their place, since building one takes seconds and starts run in threads
            if self.limit and len(self.sessions) + self._opening >= self.limit:
                raise SessionLimitReached(self.limit)
            self._opening += 1
            ended = self._ended
        session_id = str(uuid.uuid4())
        try:
            session = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
        except BaseException:
            with self._count_lock:
                self._opening -= 1
            raise
        # publish and release in one step, so a concurrent start never counts this session twice
        with self._count_lock:
            self.sessions[session_id] = session
            self._opening -= 1
            outlived_shutdown = self._ended != ended
        if outlived_shutdown:
            # a shutdown cancelled the start but not this thread, so nobody else would release the device
            self.terminate_session(session_id)
            raise RuntimeError(f"session {session_id} finished opening after the server shut its sessions down")
        return session_id

    def in_use(self) -> int:
        """Open sessions plus those still opening: the count the limit, readiness and a drain go by."""
        with self._count_lock:
            return len(self.sessions) + self._opening

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves a session by ID, or None if not found."""
        return self.sessions.get(session_id)

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session and cleans up resources."""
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
            try:
                session.event_sdk.send_all_events()
            except Exception as e:
                internal_logger.warning("Failed to flush session events: %s", e)
            session.inline_templates.clear()
        _release(session_id, getattr(session, "_session_dir", None))

    def terminate_all(self) -> None:
        """Terminates every session, and each one still opening once it opens; one failing does not spare the rest."""
        with self._count_lock:
            self._ended += 1
        for session_id in list(self.sessions):
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)
