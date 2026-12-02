import shutil
import os
import tempfile
import time
import uuid
import asyncio
from abc import ABC, abstractmethod
from typing import Any, Dict, Optional
from pathlib import Path
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.models import (
    ApiData, DriverBinding, ElementData, ErrorDefinitions, ModuleData, SessionState, SessionStatus,
    TemplateData, TestCaseNode,
)
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import MIN_SECRET_LENGTH, internal_logger, is_secret_name

_LEASE_TTL_S = 30.0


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


class SessionStore(ABC):
    """Durable recipe for each session. Layer 1 ships only the in-memory store."""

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
    def list_states(self) -> list[SessionState]:
        pass

    @abstractmethod
    def acquire_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        pass

    @abstractmethod
    def renew_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        pass

    @abstractmethod
    def release_lease(self, session_id: str, instance_id: str) -> None:
        pass


class InMemorySessionStore(SessionStore):
    """Process-local recipes. A live lease stays with its owner until it expires or is released."""

    def __init__(self) -> None:
        self._states: Dict[str, SessionState] = {}

    def put_state(self, state: SessionState) -> None:
        self._states[state.session_id] = state

    def get_state(self, session_id: str) -> Optional[SessionState]:
        return self._states.get(session_id)

    def delete_state(self, session_id: str) -> None:
        self._states.pop(session_id, None)

    def list_states(self) -> list[SessionState]:
        return list(self._states.values())

    def acquire_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        state = self._states.get(session_id)
        if state is None:
            return False
        now = time.time()
        held_by_other = state.owner_instance_id not in (None, instance_id)
        if held_by_other and (state.lease_expires_at is None or state.lease_expires_at > now):
            return False
        state.owner_instance_id = instance_id
        state.lease_expires_at = now + ttl
        state.updated_at = now
        return True

    def renew_lease(self, session_id: str, instance_id: str, ttl: float) -> bool:
        state = self._states.get(session_id)
        if state is None or (state.owner_instance_id not in (None, instance_id)):
            return False
        now = time.time()
        state.owner_instance_id = instance_id
        state.lease_expires_at = now + ttl
        state.updated_at = now
        return True

    def release_lease(self, session_id: str, instance_id: str) -> None:
        state = self._states.get(session_id)
        if state is not None and state.owner_instance_id == instance_id:
            state.owner_instance_id = None
            state.lease_expires_at = None
            state.updated_at = time.time()


class SessionManager(SessionHandler):
    """Live sessions in this process, plus the recipe other processes can read."""

    def __init__(self, store: Optional[SessionStore] = None, instance_id: Optional[str] = None):
        self.sessions: Dict[str, Session] = {}
        self.store = store if store is not None else InMemorySessionStore()
        self.instance_id = instance_id or str(uuid.uuid4())

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None) -> str:
        """Creates a new session with a unique ID."""
        session_id = str(uuid.uuid4())
        self.sessions[session_id] = _open_recorded(
            self, session_id, config, test_cases, modules, elements, apis, templates, error_definitions,
        )
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """The live session, rebuilding a driverless recipe this process does not have open."""
        return self.get_or_rehydrate(session_id)

    def get_or_rehydrate(self, session_id: str) -> Optional[Session]:
        """The live session, or a rebuilt one when the recipe has no driver to resume.

        A driver that has not opted into migration stays on the process that opened it.
        Rebuilding that recipe here would launch a second device session.
        """
        live = self.sessions.get(session_id)
        if live is not None:
            return live
        state = self.store.get_state(session_id)
        if state is None or state.status == SessionStatus.TERMINATED:
            return None
        if state.driver_binding.driver_type and not state.driver_binding.migratable:
            return None
        if not self.store.acquire_lease(session_id, self.instance_id, _LEASE_TTL_S):
            return None
        try:
            session = _session_from_state(session_id, state)
        except BaseException:
            self.store.release_lease(session_id, self.instance_id)
            raise
        self.sessions[session_id] = session
        state.status = SessionStatus.ACTIVE
        self.record_recipe(session)
        return session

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
            session.inline_templates.clear()
        state = self.store.get_state(session_id)
        owner = None if state is None else state.owner_instance_id
        # A lease held by someone else is that manager's live session, including its event manager.
        if owner == self.instance_id or (session is not None and owner is None):
            self.store.release_lease(session_id, self.instance_id)
            self.store.delete_state(session_id)
            _release(session_id, getattr(session, "_session_dir", None))

    def record_recipe(self, session: Session) -> None:
        """Point the stored recipe at the objects the session is using now.

        Modules, APIs and popup rules are replaced on the live session after it
        starts. A later rebuild reads the store, so the store has to follow.
        """
        session_id = getattr(session, "session_id", None)
        state = self.store.get_state(session_id) if session_id else None
        if state is None:
            return
        state.modules = session.modules
        state.elements = session.elements
        state.apis = session.apis
        state.templates = session.templates
        state.error_definitions = session.error_definitions
        state.config["popup_rules"] = [rule.model_dump(mode="json") for rule in session.config.popup_rules]
        state.updated_at = time.time()
        self.store.put_state(state)

    def terminate_all(self) -> None:
        """Terminates every session; one session failing to close does not spare the rest."""
        for session_id in list(self.sessions):
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)


def _copied(value: Any) -> Any:
    if value is None:
        return None
    restored = type(value).model_validate(value.model_dump(mode="json"))
    if isinstance(restored, ElementData):
        _restore_secrets(restored)
    return restored


def _restore_secrets(elements: ElementData) -> None:
    """The secrets set is not stored. A secret-named value is masked again by the rule that registered it."""
    for name, values in elements.elements.items():
        for value in values:
            text = str(value)
            if is_secret_name(name) and len(text) >= MIN_SECRET_LENGTH:
                elements.secrets.add(text)


def _driver_binding_from_config(config: Config) -> DriverBinding:
    """The first enabled driver in the recipe. It is not migratable until that driver says so."""
    for item in config.driver_sources:
        for name, details in item.items():
            if not getattr(details, "enabled", False):
                continue
            capabilities = dict(getattr(details, "capabilities", None) or {})
            device = capabilities.get("udid") or capabilities.get("appium:udid")
            return DriverBinding(
                driver_type=name,
                endpoint=getattr(details, "url", None),
                capabilities=capabilities,
                device_id=str(device) if device else None,
            )
    return DriverBinding()


def _open_recorded(
    manager: SessionManager,
    session_id: str,
    config: Config,
    test_cases: Optional[TestCaseNode],
    modules: Optional[ModuleData],
    elements: Optional[ElementData],
    apis: Optional[ApiData],
    templates: Optional[TemplateData],
    error_definitions: Optional[ErrorDefinitions],
) -> Session:
    # Evaluate and Invoke API create a store when this is missing, and that new object would not be the recipe's.
    elements = elements if elements is not None else ElementData()
    now = time.time()
    state = SessionState.model_construct(
        session_id=session_id,
        config=config.model_dump(mode="json"),
        modules=modules,
        elements=elements,
        apis=apis,
        templates=templates,
        error_definitions=error_definitions,
        inline_templates={},
        driver_binding=_driver_binding_from_config(config),
        status=SessionStatus.CREATING,
        owner_instance_id=None,
        lease_expires_at=None,
        busy=False,
        metadata={},
        created_at=now,
        updated_at=now,
    )
    manager.store.put_state(state)
    try:
        session = Session(
            session_id, config, test_cases, modules, elements, apis, templates, error_definitions,
        )
    except BaseException:
        manager.store.delete_state(session_id)
        raise
    state.elements = session.elements
    manager.store.acquire_lease(session_id, manager.instance_id, _LEASE_TTL_S)
    state.status = SessionStatus.ACTIVE
    state.updated_at = time.time()
    manager.store.put_state(state)
    return session


def _session_from_state(session_id: str, state: SessionState) -> Session:
    elements = _copied(state.elements)
    if not isinstance(elements, ElementData):
        elements = ElementData()
    return Session(
        session_id,
        Config.model_validate(state.config),
        None,
        _copied(state.modules),
        elements,
        _copied(state.apis),
        _copied(state.templates),
        _copied(state.error_definitions),
    )
