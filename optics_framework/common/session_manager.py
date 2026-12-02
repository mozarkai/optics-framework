import base64
import json
import shutil
import os
import tempfile
import uuid
import asyncio
from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, NamedTuple, Optional
from pathlib import Path
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.models import (
    TestCaseNode, ElementData, ApiData, ModuleData, TemplateData, ErrorDefinitions, parse_popup_rules,
)
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_store import SessionStore, StoredSession, Take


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


class SessionParts(NamedTuple):
    """What a session is built from, as the request that started it gave it."""

    config: Config
    modules: Optional[ModuleData]
    elements: Optional[ElementData]
    apis: Optional[ApiData]
    templates: Optional[TemplateData]


class Shared(NamedTuple):
    """The store that ``optics serve`` processes share sessions through, and how one rebuilds a session another started."""

    store: SessionStore
    rebuild: Callable[[dict[str, Any]], SessionParts]


def _drivers(session: Session) -> list[DriverInterface]:
    return list(getattr(session.driver, "instances", [session.driver] if session.driver else []))


def _held_handle(driver: DriverInterface) -> Optional[dict[str, Any]]:
    try:
        return driver.get_reattach_params()
    except OpticsError:
        return None


def _moves(session: Session) -> bool:
    """Whether another server can take the session up: its driver session outlives this server's process."""
    driver = session.driver.active_instance if session.driver else None
    return driver is None or type(driver).supports_session_migration


def _state(session: Session, server_id: str) -> dict[str, Any]:
    """What a session's requests have changed since it started, as another server needs it to take the session up."""
    driver = session.driver.active_instance if session.driver else None
    moves = _moves(session)
    handle = _held_handle(driver) if driver is not None and moves else None
    elements = session.elements if isinstance(session.elements, ElementData) else ElementData()
    templates = {}
    for name, path in session.inline_templates.items():
        with open(path, "rb") as f:
            templates[name] = {"file": os.path.basename(path), "data": base64.b64encode(f.read()).decode()}
    return {
        "variables": elements.elements,
        "secrets": sorted(elements.secrets),
        "modules": session.modules.model_dump(mode="json") if session.modules else None,
        "apis": session.apis.model_dump(mode="json") if session.apis else None,
        "popup_rules": [rule.model_dump(mode="json") for rule in session.config.popup_rules],
        "templates": templates,
        "driver": {"name": type(driver).NAME, "params": handle} if handle else None,
        "pinned_to": None if moves else server_id,
    }


def _apply_state(session: Session, state: dict[str, Any]) -> None:
    """Make a session this server built, or holds from before, what ``state`` says it is now."""
    elements = ElementData(elements=state["variables"])
    elements.secrets = set(state["secrets"])
    session.elements = elements
    session.modules = ModuleData(**state["modules"]) if state["modules"] else None
    session.apis = ApiData(**state["apis"]) if state["apis"] else None
    session.config.popup_rules = parse_popup_rules(state["popup_rules"])
    session.inline_templates.clear()
    for name, template in state["templates"].items():
        path = os.path.join(session._session_dir, os.path.basename(template["file"]))
        with open(path, "wb") as f:
            f.write(base64.b64decode(template["data"]))
        session.inline_templates[name] = path
    if state["driver"]:
        _reattach(session, state["driver"])


def _reattach(session: Session, handle: dict[str, Any]) -> None:
    """Point the session at the driver session ``handle`` names; strict, so a gone session raises and none is started."""
    for driver in _drivers(session):
        if getattr(driver, "NAME", None) != handle["name"]:
            continue
        if _held_handle(driver) != handle["params"]:
            driver.detach()
            driver.reattach(handle["params"])
        session.driver.current_instance = driver
        return
    raise OpticsError(Code.E0102, message=f"The session's {handle['name']} driver is no longer in its driver_sources.")


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution.

    Once it ``share``s a store, every ``optics serve`` process on that store shares its sessions: ``take``
    builds a session that another process started or served last, and ``give_back`` saves what a request changed.
    """

    WAIT_S = 10.0

    def __init__(self):
        self.sessions: Dict[str, Session] = {}
        self.shared: Optional[Shared] = None
        self.server_id = uuid.uuid4().hex
        self._holds: Dict[str, int] = {}
        self._gates: Dict[str, asyncio.Lock] = {}
        self._versions: Dict[str, int] = {}
        self._saved: Dict[str, str] = {}
        self._renewals: Dict[str, asyncio.Task] = {}

    def share(self, store: SessionStore, rebuild: Callable[[dict[str, Any]], SessionParts]) -> None:
        """Share sessions through ``store``; ``rebuild`` turns the request that started a session back into its parts."""
        self.shared = Shared(store, rebuild)

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None,
                       recipe: Optional[dict[str, Any]] = None) -> str:
        """Creates a new session with a unique ID; with a store, ``recipe`` is the request that other servers rebuild it from."""
        session_id = str(uuid.uuid4())
        session = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
        self.sessions[session_id] = session
        if self.shared is not None and recipe is not None:
            try:
                state = _state(session, self.server_id)
                self.shared.store.add(session_id, recipe, state)
            except BaseException:
                self.terminate_session(session_id)
                raise
            self._versions[session_id] = 1
            self._saved[session_id] = json.dumps(state, sort_keys=True)
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves a session by ID, or None if not found."""
        return self.sessions.get(session_id)

    def is_open(self, session_id: str) -> bool:
        """Whether the session still exists here or, with a store, on any server."""
        if self.shared is not None:
            return self.shared.store.exists(session_id)
        return session_id in self.sessions

    async def take(self, session_id: str) -> Optional[Session]:
        """The session, held for this request until ``give_back``; None when no server has it.

        With a store, this server holds the session's lease and has the session as the store says it is:
        built here when another server started it, and brought up to date when another server served it since.
        """
        shared = self.shared
        if shared is None:
            return self.get_session(session_id)
        async with self._gates.setdefault(session_id, asyncio.Lock()):
            if self._holds.get(session_id):
                session: Optional[Session] = self.sessions[session_id]
            else:
                session = await self._take_up(shared, session_id)
            if session is None:
                self._gates.pop(session_id, None)
            else:
                self._holds[session_id] = self._holds.get(session_id, 0) + 1
            return session

    async def give_back(self, session_id: str) -> None:
        """End this request's hold; the last one saves what the requests changed and lets go of the lease."""
        if self.shared is None:
            return
        store = self.shared.store
        async with self._gates.setdefault(session_id, asyncio.Lock()):
            self._holds[session_id] -= 1
            if self._holds[session_id]:
                return
            del self._holds[session_id]
            renewal = self._renewals.pop(session_id, None)
            if renewal is not None:
                renewal.cancel()
            session = self.sessions.get(session_id)
            if session is None:
                self._gates.pop(session_id, None)
                return  # the request ended the session
            state = await asyncio.to_thread(_state, session, self.server_id)
            text = json.dumps(state, sort_keys=True)
            changed = text != self._saved.get(session_id)
            version = await asyncio.to_thread(store.give_back, session_id, self.server_id, state if changed else None)
            if version is None:
                internal_logger.warning("Session %s was taken up by another server while this one held it; its last changes here are lost.", session_id)
                return
            self._versions[session_id] = version
            self._saved[session_id] = text

    async def _take_up(self, shared: Shared, session_id: str) -> Optional[Session]:
        store = shared.store
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.WAIT_S
        while True:
            taken, stored = await asyncio.to_thread(store.take, session_id, self.server_id)
            if taken is Take.MISSING or stored is None:
                if session_id in self.sessions:
                    await asyncio.to_thread(self._forget, session_id)  # another server ended it
                return None
            if taken is Take.TAKEN:
                break
            if loop.time() >= deadline:
                raise OpticsError(Code.E0107, message=f"Session {session_id} is busy on another server.")
            await asyncio.sleep(0.2)
        try:
            session = await asyncio.to_thread(self._bring_up_to_date, shared, stored)
        except BaseException:
            await asyncio.to_thread(store.give_back, session_id, self.server_id, None)
            raise
        self._renewals[session_id] = asyncio.create_task(self._renew(store, session_id))
        return session

    def _bring_up_to_date(self, shared: Shared, stored: StoredSession) -> Session:
        session_id = stored.session_id
        pinned = stored.state["pinned_to"]
        if pinned and pinned != self.server_id:
            raise OpticsError(Code.E0108, message=f"Session {session_id} runs in the server that started it.")
        session = self.sessions.get(session_id)
        if session is None:
            session = self._rebuild(shared, stored)
        elif stored.version != self._versions.get(session_id):
            self._apply_or_end(shared.store, session, stored)
        self._versions[session_id] = stored.version
        self._saved[session_id] = json.dumps(stored.state, sort_keys=True)
        return session

    def _rebuild(self, shared: Shared, stored: StoredSession) -> Session:
        parts = shared.rebuild(stored.recipe)
        session = Session(stored.session_id, parts.config, None, parts.modules, parts.elements, parts.apis, parts.templates)
        self.sessions[stored.session_id] = session
        self._apply_or_end(shared.store, session, stored)
        internal_logger.info("Took up session %s, which another server served before.", stored.session_id)
        return session

    def _apply_or_end(self, store: SessionStore, session: Session, stored: StoredSession) -> None:
        try:
            _apply_state(session, stored.state)
        except OpticsError as e:
            if e.code != Code.E0102:
                self._forget(stored.session_id)
                raise
            # The driver session is gone, so no server can take this session up again.
            store.remove(stored.session_id, self.server_id)
            self._forget(stored.session_id)
            raise OpticsError(Code.E0106, message=f"Session {stored.session_id} lost its driver session.", cause=e) from e

    async def _renew(self, store: SessionStore, session_id: str) -> None:
        while True:
            await asyncio.sleep(store.lease_s / 3)
            if not await asyncio.to_thread(store.renew, session_id, self.server_id):
                internal_logger.warning("Lost the lease of session %s; another server may take it up.", session_id)
                return

    def _forget(self, session_id: str) -> None:
        """Drop this server's copy of a session and leave its driver session running for the server that takes it up."""
        session = self.sessions.pop(session_id, None)
        self._versions.pop(session_id, None)
        self._saved.pop(session_id, None)
        if session is None:
            return
        for driver in _drivers(session):
            try:
                driver.detach()
            except Exception as e:
                internal_logger.warning("Failed to detach driver %s: %s", driver, e)
        try:
            session.optics.close_element_sources()
        except Exception as e:
            internal_logger.warning("Failed to close the element sources: %s", e)
        session.inline_templates.clear()
        _release(session_id, session._session_dir)

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session and cleans up resources."""
        session: Session | None = self.sessions.pop(session_id, None)
        self._versions.pop(session_id, None)
        self._saved.pop(session_id, None)
        if self.shared is not None:
            self.shared.store.remove(session_id, self.server_id)
        if session:
            # Every fallback driver, not just the first that answers: a later one may have a browser open.
            for driver in _drivers(session):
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
        """Ends every session as the server stops; one failing to close does not spare the rest.

        With a shared store, a session whose driver session outlives this server is left running for the
        server that takes it up next; only the sessions pinned to this server end.
        """
        for session_id in list(self.sessions):
            try:
                if self.shared is not None and _moves(self.sessions[session_id]):
                    self._forget(session_id)
                else:
                    self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to end session %s on shutdown: %s", session_id, e)
