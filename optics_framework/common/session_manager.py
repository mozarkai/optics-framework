import shutil
import os
import tempfile
import uuid
import asyncio
import base64
from abc import ABC, abstractmethod
from collections import OrderedDict
from contextlib import contextmanager
from threading import Lock
from typing import Dict, NamedTuple, Optional, Protocol
from pathlib import Path
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import OpticsError
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.models import (
    TestCaseNode, ElementData, ApiData, ModuleData, TemplateData, ErrorDefinitions, SessionState,
)
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger

TRANSFER_SOURCE_FIELDS = ("driver_sources", "elements_sources", "text_detection", "image_detection", "llm_models")
TRANSFER_CONFIG_FIELDS = frozenset((*TRANSFER_SOURCE_FIELDS, "ai_self_heal", "strict_element_match", "popup_rules", "permissions"))
MAX_TRANSFER_TEMPLATE_BYTES = 16 * 1024 * 1024
RECENT_TRANSFER_LIMIT = 8


class SessionHandoffConflict(Exception):
    """The session cannot move or accept a request in its current state."""


class DetachedSession(NamedTuple):
    generation: int
    transfer_id: uuid.UUID
    snapshot: SessionState | None


class SessionStore(Protocol):
    def get(self, session_id: str) -> DetachedSession | None: ...
    def put(self, state: SessionState) -> None: ...
    def remove(self, session_id: str) -> None: ...


class InMemorySessionStore:
    def __init__(self):
        # Keep generation records after snapshot eviction so stale imports still fail.
        self._generation: dict[str, tuple[int, uuid.UUID]] = {}
        self._snapshots: OrderedDict[str, SessionState] = OrderedDict()

    def get(self, session_id: str) -> DetachedSession | None:
        generation = self._generation.get(session_id)
        if generation is None:
            return None
        return DetachedSession(*generation, self._snapshots.get(session_id))

    def put(self, state: SessionState) -> None:
        if state.transfer_id is None:
            raise ValueError("Only detached snapshots can be stored.")
        sid = str(state.session_id)
        self._generation[sid] = (state.generation, state.transfer_id)
        self._snapshots[sid] = state
        self._snapshots.move_to_end(sid)
        if len(self._snapshots) > RECENT_TRANSFER_LIMIT:
            self._snapshots.popitem(last=False)

    def remove(self, session_id: str) -> None:
        self._generation.pop(session_id, None)
        self._snapshots.pop(session_id, None)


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
        self.background_tasks: set[asyncio.Task] = set()
        self.workspace_hash: str | None = None
        self.transfer_id: uuid.UUID | None = None
        self.generation = 0

    async def run_in_thread(self, function, /, *args, **kwargs):
        """A cancelled request can leave its thread running, so track it until it finishes."""
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        self.background_tasks.add(task)
        task.add_done_callback(self._thread_finished)
        return await asyncio.shield(task)

    def _thread_finished(self, task: asyncio.Task) -> None:
        self.background_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def snapshot(self) -> SessionState:
        """Copy mutable session data while the caller holds the handoff reservation."""
        driver = self.optics.migration_driver()
        driver_id = driver.get_driver_session_id() if driver else None
        if not driver_id:
            raise SessionHandoffConflict("Live handoff requires one supported, active driver.")
        if self.test_cases or self.templates or self.error_definitions or self.config.project_path:
            raise SessionHandoffConflict("This session depends on a local test project.")
        remaining = MAX_TRANSFER_TEMPLATE_BYTES
        templates = {}
        for name, path in self.inline_templates.items():
            with Path(path).open("rb") as image:
                raw = image.read(remaining + 1)
            remaining -= len(raw)
            if remaining < 0:
                raise SessionHandoffConflict("Session templates exceed the 16 MiB handoff limit.")
            templates[name] = base64.b64encode(raw).decode("ascii")
        config = self.config.model_dump(mode="json", include=TRANSFER_CONFIG_FIELDS)
        # Disabled sources may contain credentials and will never be rebuilt.
        for field in TRANSFER_SOURCE_FIELDS:
            config[field] = [{name: source} for item in config[field] for name, source in item.items() if source["enabled"]]
        return SessionState(
            session_id=self.session_id,
            driver_id=driver_id,
            generation=self.generation,
            config=config,
            modules=self.modules,
            elements=self.elements,
            apis=self.apis,
            inline_templates=templates,
            workspace_hash=self.workspace_hash,
        ).model_copy(deep=True)


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution."""

    def __init__(self, store: SessionStore | None = None):
        self.sessions: Dict[str, Session] = {}
        self.store = store if store is not None else InMemorySessionStore()
        self._lock = Lock()
        self._requests: dict[str, int] = {}
        self._handoffs: set[str] = set()

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None) -> str:
        """Creates a new session with a unique ID."""
        session_id = str(uuid.uuid4())
        self.sessions[session_id] = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves a session by ID, or None if not found."""
        return self.sessions.get(session_id)

    @contextmanager
    def request(self, session_id: str):
        """Hold the session for the lifetime of an HTTP request, including streaming."""
        with self._lock:
            if session_id in self._handoffs or self.store.get(session_id) is not None:
                raise SessionHandoffConflict("Session handoff in progress or completed on this server.")
            self._requests[session_id] = self._requests.get(session_id, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._requests[session_id] -= 1
                if not self._requests[session_id]:
                    del self._requests[session_id]

    @contextmanager
    def handoff(self, session_id: str):
        """Reserve one session while leaving the lock free for other sessions."""
        with self._lock:
            session = self.get_session(session_id)
            if self._requests.get(session_id) or session_id in self._handoffs or (session and session.background_tasks):
                raise SessionHandoffConflict("Session has an active request or stream.")
            self._handoffs.add(session_id)
        try:
            yield
        finally:
            with self._lock:
                self._handoffs.remove(session_id)

    def detach(self, session: Session, snapshot: SessionState) -> SessionState:
        """Detach an idle session reserved by the handoff context."""
        driver = session.optics.migration_driver()
        if driver is None:
            raise SessionHandoffConflict("This driver cannot detach.")
        detached = snapshot.model_copy(update={"transfer_id": uuid.uuid4(), "generation": session.generation + 1})
        # Save the snapshot first so a store failure leaves the driver connected.
        with self._lock:
            self.store.put(detached)
        try:
            driver.detach()
        except BaseException as exc:
            with self._lock:
                self.store.remove(session.session_id)
            if isinstance(exc, OpticsError):
                raise SessionHandoffConflict("The source could not verify the driver for handoff.") from exc
            raise
        del self.sessions[session.session_id]
        self._release_runtime(session)
        return detached

    def restore(self, state: SessionState, config: Config, templates: dict[str, bytes]) -> None:
        """Build a runtime reserved by the handoff context and publish after attach succeeds."""
        sid = str(state.session_id)
        session = self.get_session(sid)
        if session is not None:
            if self._same_transfer(session, state):
                return
            raise SessionHandoffConflict("A different session is already active for this ID.")
        previous = self.store.get(sid)
        # A delayed retry can arrive after this server has moved the session onward.
        if previous is not None and (
            state.generation < previous.generation
            or (state.generation == previous.generation and state.transfer_id != previous.transfer_id)
        ):
            raise SessionHandoffConflict("A newer handoff has already taken place for this session.")
        session = Session(sid, config, None, state.modules, state.elements, state.apis)
        try:
            driver = session.optics.migration_driver()
            if driver is None:
                raise SessionHandoffConflict("This driver cannot attach to a transferred session.")
            # Check destination dependencies before opening a client to the live session.
            session.optics.get_element_source()
            session.optics.get_text_detection()
            session.optics.get_image_detection()
            for name, raw in templates.items():
                path = Path(session._session_dir) / f"{uuid.uuid4()}.png"
                path.write_bytes(raw)
                session.inline_templates[name] = str(path)
            driver.attach_existing_session(state.driver_id)
        except BaseException:
            self._release_runtime(session)
            raise
        session.workspace_hash = state.workspace_hash
        session.transfer_id = state.transfer_id
        session.generation = state.generation
        with self._lock:
            self.store.remove(sid)
        self.sessions[sid] = session

    @staticmethod
    def _same_transfer(session: Session, state: SessionState) -> bool:
        driver = session.optics.migration_driver()
        return (
            session.transfer_id == state.transfer_id
            and session.generation == state.generation
            and driver is not None
            and driver.get_driver_session_id() == state.driver_id
        )

    @staticmethod
    def _release_runtime(session: Session) -> None:
        try:
            session.optics.close_element_sources()
        except Exception as e:
            internal_logger.warning("Failed to close the element sources: %s", e)
        session.inline_templates.clear()
        _release(session.session_id, session._session_dir)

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
            self._release_runtime(session)
        else:
            _release(session_id, None)

    def terminate_all(self) -> None:
        """Terminates every session; one session failing to close does not spare the rest."""
        for session_id in list(self.sessions):
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)
