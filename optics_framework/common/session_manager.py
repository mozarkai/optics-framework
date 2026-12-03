import base64
import shutil
import os
import tempfile
import threading
import time
import uuid
import asyncio
from abc import ABC, abstractmethod
from contextlib import AbstractContextManager, contextmanager, nullcontext
from typing import Any, Callable, Dict, Iterator, Optional
from pathlib import Path
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.models import TestCaseNode, ElementData, ApiData, ModuleData, TemplateData, ErrorDefinitions
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_store import (
    DriverBinding, SessionOwnedElsewhere, SessionState, SessionStatus, SessionStore, encode_template,
)

LEASE_WAIT_ENV = "OPTICS_SESSION_LEASE_WAIT_S"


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
        # With a session store: the state version this object matches, and the manager's hold on the
        # session for one step. Without one, a step needs no hold.
        self.state_version = 0
        self.caller: Optional[str] = None
        self.turn: Callable[[], AbstractContextManager[None]] = nullcontext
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


def _driver_instances(session: Session) -> list:
    return list(getattr(session.driver, "instances", [session.driver] if session.driver else []))


def _active_driver(session: Session) -> Any:
    return getattr(session.driver, "active_instance", None)


def _binding(session: Session) -> Optional[DriverBinding]:
    """Where the session's driver lives now, and whether another instance could reach it."""
    driver = _active_driver(session)
    if driver is None:
        return None
    migratable = bool(getattr(driver, "supports_session_migration", False))
    return DriverBinding(
        driver_type=str(getattr(driver, "NAME", type(driver).__name__.lower())),
        migratable=migratable,
        reattach=driver.get_reattach_params() if migratable else {},
    )


class SessionManager(SessionHandler):
    """Manages sessions for both local and hosted execution.

    Without a store, sessions live in this process alone. With one, each session's state is kept
    in the store and the live ``Session`` here is a copy any instance can rebuild (#351).
    """

    def __init__(self, store: Optional[SessionStore] = None):
        self.sessions: Dict[str, Session] = {}
        self.store = store
        self.instance_id = uuid.uuid4().hex
        self._lease_wait_s = float(os.environ.get(LEASE_WAIT_ENV, "60"))
        self._rebuilding = threading.RLock()
        self._saved: Dict[str, str] = {}

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None) -> str:
        """Creates a new session with a unique ID."""
        session_id = str(uuid.uuid4())
        if self.store is not None:
            self._drop_ended()
        session = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
        self.sessions[session_id] = session
        if self.store is not None:
            self._adopt(session)
            self.save_session(session)
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """The live session, or None if there is none.

        With a store, a session another instance started is rebuilt here from its state.

        Raises:
            SessionOwnedElsewhere: its driver cannot be reached from this instance.
        """
        local = self.sessions.get(session_id)
        if self.store is None:
            return local
        state = self.store.get_state(session_id)
        if state is None:
            if local is not None:
                # Another instance ended it.
                self._let_go(session_id)
            return None
        with self._rebuilding:
            local = self.sessions.get(session_id)
            if local is None:
                return self._rehydrate(state)
            self._refresh(local, state)
            return local

    def session_exists(self, session_id: str) -> bool:
        """Whether the session is alive on this instance or in the store, without rebuilding it."""
        if session_id in self.sessions:
            return True
        return self.store is not None and self.store.get_state(session_id) is not None

    def save_session(self, session: Session) -> None:
        """Write the session's state to the store, if it differs from what is there."""
        if self.store is None:
            return
        binding = _binding(session)
        elements = session.elements if isinstance(session.elements, ElementData) else None
        inline = {name: encode_template(path) for name, path in session.inline_templates.items() if os.path.exists(path)}
        state = SessionState(
            session_id=session.session_id,
            config=session.config,
            modules=session.modules,
            elements=elements,
            secrets=sorted(elements.secrets) if elements else [],
            apis=session.apis,
            templates=session.templates,
            inline_templates=inline,
            driver_binding=binding,
            status=SessionStatus.ACTIVE if binding and (binding.reattach or not binding.migratable) else SessionStatus.CREATING,
            owner_instance_id=self.instance_id,
            caller=session.caller,
        )
        body = state.model_dump_json(exclude={"version", "created_at", "updated_at", "owner_instance_id"})
        if self._saved.get(session.session_id) == body:
            return
        stored = self.store.get_state(session.session_id)
        if stored is not None:
            state.created_at = stored.created_at
            if not (binding and binding.migratable):
                # A session that cannot move stays with the instance that started it.
                state.owner_instance_id = stored.owner_instance_id
        state.version = (stored.version if stored else 0) + 1
        self.store.put_state(state)
        self._saved[session.session_id] = body
        session.state_version = state.version

    def _adopt(self, session: Session) -> None:
        store = self.store
        if store is not None:
            session.turn = lambda: self._turn(session, store)

    @contextmanager
    def _turn(self, session: Session, store: SessionStore) -> Iterator[None]:
        """Hold the session for one step: no other instance changes it meanwhile, and they see the result."""
        session_id = session.session_id
        deadline = time.monotonic() + self._lease_wait_s
        while not store.acquire_lease(session_id, self.instance_id):
            if time.monotonic() >= deadline:
                raise SessionOwnedElsewhere(
                    f"Session {session_id} is busy on another server instance; try again when its step is over."
                )
            time.sleep(0.05)
        try:
            state = store.get_state(session_id)
            if state is not None:
                with self._rebuilding:
                    self._refresh(session, state)
            try:
                yield
            finally:
                if state is not None and store.get_state(session_id) is not None:
                    self.save_session(session)
        finally:
            store.release_lease(session_id, self.instance_id)

    def _refresh(self, session: Session, state: SessionState) -> None:
        """Bring this instance's copy up to the stored state another instance wrote."""
        session.caller = state.caller
        if state.version == session.state_version:
            return
        if isinstance(session.elements, ElementData) and state.elements is not None and session.elements is not state.elements:
            # In place: keywords built for a running step hold this object.
            stored = dict(state.elements.elements)
            session.elements.elements.clear()
            session.elements.elements.update(stored)
            session.elements.secrets.clear()
            session.elements.secrets.update(state.secrets)
        session.modules = state.modules
        session.apis = state.apis
        session.config.popup_rules = state.config.popup_rules
        self._write_inline_templates(session, state)
        self._reattach(session, state.driver_binding)
        session.state_version = state.version
        self._saved.pop(session.session_id, None)

    @staticmethod
    def _write_inline_templates(session: Session, state: SessionState) -> None:
        for name in set(session.inline_templates) - set(state.inline_templates):
            del session.inline_templates[name]
        for index, (name, image) in enumerate(sorted(state.inline_templates.items())):
            path = os.path.join(session._session_dir, f"stored_{index}.png")
            Path(path).write_bytes(base64.b64decode(image))
            session.inline_templates[name] = path

    @staticmethod
    def _reattach(session: Session, binding: Optional[DriverBinding]) -> None:
        if binding is None or not binding.migratable:
            return
        for driver in _driver_instances(session):
            if getattr(driver, "NAME", None) == binding.driver_type:
                driver.reattach(binding.reattach)
                session.driver.current_instance = driver
                return

    def _rehydrate(self, state: SessionState) -> Session:
        """Build the live session here from its stored state, reaching the driver it already has."""
        binding = state.driver_binding
        if binding is None or not binding.migratable or not binding.reattach:
            kind = binding.driver_type if binding else "unstarted"
            raise SessionOwnedElsewhere(
                f"Session {state.session_id} lives on another server instance, and its {kind} driver "
                "cannot be reached from this one. Run one worker, or use a driver that can move: "
                "Appium, or Playwright on a remote browser with context: existing."
            )
        elements = state.elements
        if elements is not None:
            elements.secrets.update(state.secrets)
        session = Session(state.session_id, state.config, None, state.modules, elements, state.apis, state.templates)
        try:
            self._adopt(session)
            self._refresh(session, state)
        except BaseException:
            self._close(session, end_driver=False)
            raise
        self.sessions[state.session_id] = session
        internal_logger.info("Rebuilt session %s on instance %s", state.session_id, self.instance_id)
        return session

    def _close(self, session: Session, end_driver: bool) -> None:
        """Release what the live session holds; ``end_driver`` False leaves its device or browser running."""
        # Every fallback driver, not just the first that answers: a later one may have a browser open.
        for driver in _driver_instances(session):
            try:
                driver.terminate() if end_driver else driver.detach()
            except Exception as e:
                internal_logger.warning("Failed to %s driver %s: %s", "terminate" if end_driver else "detach", driver, e)
        try:
            session.optics.close_element_sources()
        except Exception as e:
            internal_logger.warning("Failed to close the element sources: %s", e)
        session.inline_templates.clear()
        _release(session.session_id, getattr(session, "_session_dir", None))

    def _let_go(self, session_id: str) -> None:
        """Drop this instance's copy of a session and keep the session itself alive."""
        session = self.sessions.pop(session_id, None)
        self._saved.pop(session_id, None)
        if session is not None:
            self._close(session, end_driver=False)

    def _drop_ended(self) -> None:
        """Let go of the copies of sessions that another instance has ended."""
        for session_id in list(self.sessions):
            if self.store is not None and self.store.get_state(session_id) is None:
                self._let_go(session_id)

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session and cleans up resources."""
        if self.store is not None and session_id not in self.sessions:
            # Ending it means ending its driver, so this instance has to reach that first.
            self.get_session(session_id)
        session: Session | None = self.sessions.pop(session_id, None)
        self._saved.pop(session_id, None)
        if session:
            self._close(session, end_driver=True)
        else:
            _release(session_id, None)
        if self.store is not None:
            self.store.delete_state(session_id)

    def terminate_all(self) -> None:
        """Ends every session of this instance; one session failing to close does not spare the rest.

        With a store, a session that can move is let go instead: another instance, or this
        server after a restart, carries on with it.
        """
        for session_id, session in list(self.sessions.items()):
            try:
                binding = _binding(session) if self.store is not None else None
                if binding is not None and binding.migratable:
                    self._let_go(session_id)
                else:
                    self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)
