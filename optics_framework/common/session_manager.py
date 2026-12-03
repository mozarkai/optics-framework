import base64
import math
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
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_store import (
    DEFAULT_LEASE_S, DriverBinding, SessionEnded, SessionOwnedElsewhere, SessionState, SessionStatus, SessionStore,
    encode_template,
)

LEASE_WAIT_ENV = "OPTICS_SESSION_LEASE_WAIT_S"
DEFAULT_LEASE_WAIT_S = 60.0
# How long a session stays with the instance whose driver holds something only it has.
PIN_S = 600.0
# What a stored state says that is this instance's own, so it is no change to the session.
_UNSHARED: Any = {
    "version": True, "created_at": True, "updated_at": True, "owner_instance_id": True,
    "config": {"execution_output_path", "json_path"},
}


def lease_wait_s() -> float:
    """How long a step waits for a session another instance holds, from ``OPTICS_SESSION_LEASE_WAIT_S``."""
    raw = os.environ.get(LEASE_WAIT_ENV, "").strip()
    if not raw:
        return DEFAULT_LEASE_WAIT_S
    try:
        wait = float(raw)
    except ValueError:
        wait = math.nan
    if not math.isfinite(wait) or wait < 0:
        raise OpticsError(Code.E0501, f"{LEASE_WAIT_ENV} must be a number of seconds from 0 up, not {raw!r}")
    return wait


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
        self.driver_version = 0
        self.caller: Optional[str] = None
        self.turn: Callable[..., AbstractContextManager[None]] = nullcontext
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


def _binding(session: Session, instance_id: Optional[str] = None) -> Optional[DriverBinding]:
    """Where the session's driver lives now, and whether another instance could reach it."""
    driver = _active_driver(session)
    if driver is None:
        return None
    # A session running a suite stays where it started: its test cases are not in the stored state.
    migratable = bool(getattr(driver, "supports_session_migration", False)) and session.test_cases is None
    pinned = migratable and instance_id is not None and bool(getattr(driver, "holds_local_state", bool)())
    return DriverBinding(
        driver_type=str(getattr(driver, "NAME", type(driver).__name__.lower())),
        migratable=migratable,
        reattach=driver.get_reattach_params() if migratable else {},
        pinned_to=instance_id if pinned else None,
        pinned_until=time.time() + PIN_S if pinned else 0.0,
    )


def _hold(session: Session, held: bool) -> None:
    """Tell the session's drivers whether this instance is running a step of it."""
    for driver in _driver_instances(session):
        hold = getattr(driver, "hold_turn", None)
        if hold is not None:
            hold(held)


class SessionManager(SessionHandler):
    """Manages sessions for both local and hosted execution.

    Without a store, sessions live in this process alone. With one, each session's state is kept
    in the store and the live ``Session`` here is a copy any instance can rebuild (#351).
    """

    def __init__(self, store: Optional[SessionStore] = None):
        self.sessions: Dict[str, Session] = {}
        self.store = store
        self.instance_id = uuid.uuid4().hex
        # None: read OPTICS_SESSION_LEASE_WAIT_S when a step first waits, which only a store makes it do.
        self._lease_wait_s: Optional[float] = None
        # How long a hold lasts unrenewed, which is how long a session waits for a holder that died.
        self._lease_s = DEFAULT_LEASE_S
        self._rebuilding = threading.RLock()
        self._saved: Dict[str, str] = {}
        # The lease of each step this instance is running now, by session.
        self._leases: Dict[str, str] = {}

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None,
                       caller: Optional[str] = None) -> str:
        """Creates a new session with a unique ID; ``caller`` is the API caller that owns it."""
        session_id = str(uuid.uuid4())
        if self.store is not None:
            self._drop_ended()
        session = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
        session.caller = caller
        if self.store is not None:
            self._adopt(session)
            try:
                self.save_session(session)
            except BaseException:
                # Nobody was given the id, so nobody could end what the session already holds.
                self._close(session, end_driver=True)
                self._saved.pop(session_id, None)
                try:
                    self.store.delete_state(session_id)
                except Exception as e:
                    internal_logger.warning("Failed to remove the state of session %s: %s", session_id, e)
                raise
        self.sessions[session_id] = session
        return session_id

    def get_session(self, session_id: str) -> Optional[Session]:
        """The live session, or None if there is none.

        With a store, a session another instance started is rebuilt here from its state, and this
        instance's copy gets the data another instance changed. Its driver is only moved by a step
        (``Session.turn``), and nothing changes under a step this instance is running.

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
            if session_id not in self._leases:
                self._refresh(local, state, driver=False)
            return local

    def session_exists(self, session_id: str) -> bool:
        """Whether the session is alive on this instance or in the store, without rebuilding it."""
        if session_id in self.sessions:
            return True
        return self.store is not None and self.store.get_state(session_id) is not None

    def stored_caller(self, session_id: str) -> tuple[bool, Optional[str]]:
        """Whether the store knows the session, and the caller that owns it: asked before rebuilding it."""
        state = self.store.get_state(session_id) if self.store is not None else None
        return (True, state.caller) if state is not None else (False, None)

    def save_session(self, session: Session, lease: Optional[str] = None) -> bool:
        """Write the session's state to the store, if it differs from what is there.

        With ``lease``, the lease of the step that changed it: False, and nothing is written, when
        that lease no longer holds the session.
        """
        if self.store is None:
            return True
        binding = _binding(session, self.instance_id)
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
            error_definitions=session.error_definitions,
            inline_templates=inline,
            driver_binding=binding,
            owner_instance_id=self.instance_id,
            caller=session.caller,
        )
        self._set_status(state)
        body = state.model_dump_json(exclude=_UNSHARED)
        if self._saved.get(session.session_id) == body:
            return True
        stored = self.store.get_state(session.session_id)
        if stored is not None:
            kept = stored.driver_binding
            if (binding and binding.migratable and not binding.reattach
                    and kept and kept.driver_type == binding.driver_type and kept.reattach):
                # The driver could not say where its session is just now: what it last said still leads there.
                binding.reattach = dict(kept.reattach)
                self._set_status(state)
                body = state.model_dump_json(exclude=_UNSHARED)
            state.created_at = stored.created_at
            if not (binding and binding.migratable):
                # A session that cannot move stays with the instance that started it.
                state.owner_instance_id = stored.owner_instance_id
            if stored.model_dump_json(exclude=_UNSHARED) == body:
                # A step that changed nothing: no new version for the other instances to read.
                self._saved[session.session_id] = body
                session.state_version = session.driver_version = stored.version
                return True
        state.version = (stored.version if stored else 0) + 1
        if not self.store.put_state(state, lease):
            return False
        self._saved[session.session_id] = body
        session.state_version = session.driver_version = state.version
        return True

    @staticmethod
    def _set_status(state: SessionState) -> None:
        binding = state.driver_binding
        started = binding is not None and (bool(binding.reattach) or not binding.migratable)
        state.status = SessionStatus.ACTIVE if started else SessionStatus.CREATING

    def _adopt(self, session: Session) -> None:
        store = self.store
        if store is not None:
            session.turn = lambda wait_s=None: self._turn(session, store, wait_s)
            _hold(session, False)

    def _take(self, store: SessionStore, session_id: str, wait_s: Optional[float] = None) -> str:
        """The lease of the session, waiting ``wait_s`` (default: the configured wait) for another holder."""
        if wait_s is None:
            wait_s = self._lease_wait_s if self._lease_wait_s is not None else lease_wait_s()
        deadline = time.monotonic() + wait_s
        while (lease := store.acquire_lease(session_id, self.instance_id, self._lease_s)) is None:
            if time.monotonic() >= deadline:
                raise SessionOwnedElsewhere(
                    f"Session {session_id} is busy on another server instance; try again when its step is over."
                )
            time.sleep(0.05)
        return lease

    def _keep(self, store: SessionStore, session_id: str, lease: str) -> threading.Event:
        """Renew the lease until the answered event is set, so a long step keeps the session."""
        over = threading.Event()
        lease_s = self._lease_s

        def renew() -> None:
            while not over.wait(lease_s / 3):
                try:
                    if not store.renew_lease(session_id, lease, lease_s):
                        internal_logger.error("This instance lost its hold on session %s during a step", session_id)
                        return
                except Exception as e:
                    internal_logger.warning("Could not renew the hold on session %s: %s", session_id, e)

        threading.Thread(target=renew, name=f"optics-lease-{session_id[:8]}", daemon=True).start()
        return over

    @contextmanager
    def _turn(self, session: Session, store: SessionStore, wait_s: Optional[float] = None) -> Iterator[None]:
        """Hold the session for one step: no other instance changes it meanwhile, and they see the result."""
        session_id = session.session_id
        lease = self._take(store, session_id, wait_s)
        try:
            state = store.get_state(session_id)
            if state is None:
                raise SessionEnded(f"Session {session_id} has ended.")
            binding = state.driver_binding
            if binding is not None and binding.pinned_elsewhere(self.instance_id):
                raise SessionOwnedElsewhere(
                    f"Session {session_id} has a download waiting on another server instance; "
                    "try again to reach that instance, or collect the download first."
                )
            with self._rebuilding:
                self._leases[session_id] = lease
                self._refresh(session, state)
            over = self._keep(store, session_id, lease)
            _hold(session, True)
            try:
                yield
            except BaseException:
                self._end_turn(session, store, lease, over)
                raise
            if not self._end_turn(session, store, lease, over):
                raise SessionOwnedElsewhere(
                    f"This server instance lost its hold on session {session_id} during the step, "
                    "so what the step changed was not kept; run the step again."
                )
        finally:
            with self._rebuilding:
                self._leases.pop(session_id, None)
            store.release_lease(session_id, lease)

    def _end_turn(self, session: Session, store: SessionStore, lease: str, over: threading.Event) -> bool:
        """Stop renewing and store what the step changed; False if another instance took the session meanwhile."""
        over.set()
        _hold(session, False)
        if store.get_state(session.session_id) is None:
            return True  # the step ended the session
        if self.save_session(session, lease):
            return True
        internal_logger.error("The state of session %s was not stored: its hold was lost", session.session_id)
        return False

    def _refresh(self, session: Session, state: SessionState, driver: bool = True) -> None:
        """Bring this instance's copy up to the stored state another instance wrote.

        Never back to an older state: a lookup may have read one before a step stored a newer one.
        """
        session.caller = state.caller
        if state.version > session.state_version:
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
            session.state_version = state.version
            self._saved.pop(session.session_id, None)
        if driver and state.version > session.driver_version:
            self._reattach(session, state.driver_binding)
            session.driver_version = state.version

    @staticmethod
    def _write_inline_templates(session: Session, state: SessionState) -> None:
        for name in set(session.inline_templates) - set(state.inline_templates):
            del session.inline_templates[name]
        # A folder of their own: an upload is written beside it, under a name its caller chooses.
        folder = os.path.join(session._session_dir, "restored")
        os.makedirs(folder, exist_ok=True)
        for index, (name, image) in enumerate(sorted(state.inline_templates.items())):
            path = os.path.join(folder, f"stored_{index}.png")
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
                "Appium, or Playwright on a remote browser with protocol: cdp and context: existing."
            )
        if binding.pinned_elsewhere(self.instance_id):
            raise SessionOwnedElsewhere(
                f"Session {state.session_id} has a download waiting on another server instance; "
                "try again to reach that instance."
            )
        elements = state.elements
        if elements is not None:
            elements.secrets.update(state.secrets)
        session = Session(
            state.session_id, state.config, None, state.modules, elements, state.apis,
            state.templates, state.error_definitions,
        )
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

    def _unpin(self, session_id: str) -> None:
        """Free a session this instance kept for a download it is about to lose anyway."""
        state = self.store.get_state(session_id) if self.store is not None else None
        binding = state.driver_binding if state is not None else None
        if self.store is not None and state is not None and binding is not None and binding.pinned_to == self.instance_id:
            internal_logger.warning("Session %s moves on without the download this instance held", session_id)
            binding.pinned_to, binding.pinned_until = None, 0.0
            state.version += 1
            self.store.put_state(state)

    def _drop_ended(self) -> None:
        """Let go of the copies of sessions that another instance has ended."""
        for session_id in list(self.sessions):
            if self.store is not None and self.store.get_state(session_id) is None:
                self._let_go(session_id)

    def _end(self, session_id: str) -> None:
        session: Session | None = self.sessions.pop(session_id, None)
        self._saved.pop(session_id, None)
        if session:
            self._close(session, end_driver=True)
        else:
            _release(session_id, None)
        if self.store is not None:
            self.store.delete_state(session_id)

    def terminate_session(self, session_id: str, wait_s: Optional[float] = None) -> None:
        """Terminates a session and cleans up resources.

        With a store, as a step of the session: not while another instance runs one.

        Raises:
            SessionOwnedElsewhere: another instance holds the session, or its driver cannot be reached from here.
        """
        store = self.store
        if store is None or store.get_state(session_id) is None:
            self._end(session_id)
            return
        lease = self._take(store, session_id, wait_s)
        try:
            if session_id not in self.sessions and store.get_state(session_id) is not None:
                # Ending it means ending its driver, so this instance has to reach that first.
                self.get_session(session_id)
            self._end(session_id)
        finally:
            store.release_lease(session_id, lease)

    def terminate_all(self) -> None:
        """Ends every session of this instance; one session failing to close does not spare the rest.

        With a store, a session that can move is let go instead: another instance, or this
        server after a restart, carries on with it.
        """
        for session_id, session in list(self.sessions.items()):
            try:
                binding = _binding(session) if self.store is not None else None
                if binding is not None and binding.migratable:
                    self._unpin(session_id)
                    self._let_go(session_id)
                    continue
                try:
                    self.terminate_session(session_id, wait_s=0)
                except SessionOwnedElsewhere:
                    # A step of this very instance still runs; the server is stopping all the same.
                    self._end(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)
