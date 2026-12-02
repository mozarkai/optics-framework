import shutil
import os
import tempfile
import threading
import uuid
import asyncio
from abc import ABC, abstractmethod
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Dict, Optional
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
        self.caller_id: str | None = None
        self.reservation_transferred = False
        self._close_lock = threading.Lock()
        self._closed = False
        self._close_done = threading.Event()
        self._revoked = False
        if _during_init is not None:
            _during_init()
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
        # Routing swaps the wrapper's instances list. Teardown must keep the drivers configured here.
        self._configured_drivers = _driver_roster(self.driver)
        self._stream_loop: asyncio.AbstractEventLoop | None = None
        try:
            self._stream_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._stream_loop = None
        self.event_queue = asyncio.Queue()
        self.keyword_lock = asyncio.Lock()

    def note_stream_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """The loop that reads this session's event stream. A worker thread must not touch that queue."""
        self._stream_loop = loop

    def mark_revoked(self) -> None:
        """The caller's credential is gone. A start that has not answered yet must not return this id."""
        with self._close_lock:
            self._revoked = True

    def was_revoked(self) -> bool:
        with self._close_lock:
            return self._revoked

    def claim_close(self) -> bool:
        """True for the one caller that may stop this session's driver and delete its files."""
        with self._close_lock:
            if self._closed:
                return False
            self._closed = True
            return True

    def mark_close_finished(self) -> None:
        """The driver stop has finished. Another closer waiting on it can continue."""
        self._close_done.set()

    def wait_closed(self) -> None:
        """Block until the closer that won :meth:`claim_close` has finished the driver stop."""
        self._close_done.wait()


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution."""

    def __init__(self):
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
        # Insert only after caller_id is set, so another request cannot observe an unowned session.
        session = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
        session.caller_id = _owner.get()
        if _before_insert is not None:
            _before_insert()
        gate = _keep_published.get()
        if gate is not None and not gate(session, False):
            raise StartNotKept(session, False)

        def insert() -> Session:
            self.sessions[session_id] = session
            return session

        def retract() -> Session | None:
            return self.sessions.pop(session_id, None)

        if _publisher is None:
            insert()
        elif not _publisher(session.caller_id, insert, retract):
            self.discard_unpublished(session)
            raise SessionNotPublished
        if gate is not None and not gate(session, True):
            raise StartNotKept(session, True)
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """Retrieves a session by ID, or None if not found."""
        return self.sessions.get(session_id)

    def take(self, session_id: str) -> Session | None:
        """Remove a session and account for its slot. None when another closer already removed it."""
        def pop() -> Session | None:
            return self.sessions.pop(session_id, None)

        if _take is None:
            return pop()
        return _take(pop)

    def terminate_session(self, session_id: str) -> None:
        """Terminates a session and cleans up resources."""
        session = self.take(session_id)
        if session is not None:
            _stop_session(session)
            return
        waiting = _closing_of(session_id) if _closing_of is not None else None
        if waiting is not None:
            waiting.wait_closed()
        else:
            _release(session_id, None)

    def discard_unpublished(self, session: Session) -> None:
        """Close a session that never became visible, or one retracted at publication."""
        self.take(session.session_id)
        _stop_session(session)

    def close_detached(self, session: Session) -> None:
        """Close a session already removed from the registry. A second caller does not stop it again."""
        self.take(session.session_id)
        _stop_session(session)

    def terminate_all(self) -> None:
        """Terminates every session; one session failing to close does not spare the rest."""
        for session_id in list(self.sessions):
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)


def _driver_roster(driver: object) -> list:
    """Every driver a session was given. Independent of a temporary routed subset."""
    if driver is None:
        return []
    roster = getattr(driver, "instances", None)
    if roster:
        return list(roster)
    return [driver]


def _stop_session(session: Session) -> None:
    """Close the drivers and files a session holds. The caller has already taken it out of the map.

    The loser of the close waits until the winner has stopped the driver, and does not stop it again.
    """
    if not session.claim_close():
        session.wait_closed()
        return
    try:
        roster = getattr(session, "_configured_drivers", None)
        if roster is None:
            roster = _driver_roster(getattr(session, "driver", None))
        for driver in roster:
            try:
                driver.terminate()
            except Exception as e:
                internal_logger.warning("Failed to terminate driver %s: %s", driver, e)
        try:
            session.optics.close_element_sources()
        except Exception as e:
            internal_logger.warning("Failed to close the element sources: %s", e)
        session.inline_templates.clear()
        _release(session.session_id, session._session_dir)
    finally:
        finished = _on_close_finished
        if finished is not None:
            try:
                finished(session)
            except Exception as exc:
                internal_logger.warning("Failed to finish closing session %s: %s", session.session_id, exc)
        session.mark_close_finished()


class SessionNotPublished(Exception):
    """The caller's access ended before the session became visible."""


class StartNotKept(Exception):
    """The start was abandoned. The worker closes ``session``; it is published only when ``published`` is set."""

    def __init__(self, session: Session, published: bool) -> None:
        self.session = session
        self.published = published


_Publish = Callable[[str | None, Callable[[], Any], Callable[[], Any]], bool]
_Take = Callable[[Callable[[], Optional[Session]]], Optional[Session]]
_ClosingOf = Callable[[str], Optional[Session]]
_Closed = Callable[[Session], None]
_Gate = Callable[[Session, bool], bool]
_during_init: Callable[[], None] | None = None
_before_insert: Callable[[], None] | None = None
_publisher: _Publish | None = None
_take: _Take | None = None
_closing_of: _ClosingOf | None = None
_on_close_finished: _Closed | None = None
_owner: ContextVar[str | None] = ContextVar("optics_session_owner", default=None)
_keep_published: ContextVar[_Gate | None] = ContextVar("optics_keep_published", default=None)


def set_creation_hooks(
    *, during_init: Callable[[], None] | None = None, before_insert: Callable[[], None] | None = None,
) -> None:
    """Block inside ``Session`` construction or just before it is inserted. Tests use this."""
    global _during_init, _before_insert
    _during_init = during_init
    _before_insert = before_insert


def clear_creation_hooks() -> None:
    set_creation_hooks()


@contextmanager
def publishing(gate: _Gate):
    """Let ``create_session`` ask ``gate`` whether this start still wants the session published."""
    token = _keep_published.set(gate)
    try:
        yield
    finally:
        _keep_published.reset(token)


def bind_publisher(publisher: _Publish | None) -> None:
    """Gate insertion. Unset, a session is inserted as soon as it is built."""
    global _publisher
    _publisher = publisher


def bind_close_accounting(
    take: _Take | None, closing_of: _ClosingOf | None, on_finished: _Closed | None,
) -> None:
    """Count a removed session, find one that is already closing, and release that count when it stops."""
    global _take, _closing_of, _on_close_finished
    _take = take
    _closing_of = closing_of
    _on_close_finished = on_finished


@contextmanager
def session_owner(caller: str | None):
    """Bind the caller copied onto sessions created here, including on a worker thread."""
    token = _owner.set(caller)
    try:
        yield
    finally:
        _owner.reset(token)
