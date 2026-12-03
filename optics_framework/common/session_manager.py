import base64
import json
import shutil
import os
import tempfile
import uuid
import asyncio
from abc import ABC, abstractmethod
from contextlib import contextmanager
from functools import partial
from typing import Any, Callable, Dict, NamedTuple, Optional
from pathlib import Path
from weakref import WeakValueDictionary
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.models import (
    TestCaseNode, ElementData, ApiData, ModuleData, TemplateData, ErrorDefinitions,
)
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_liveness import BackendSessionGone
from optics_framework.common.test_context import DriverLease, driver_lease
from optics_framework.common.session_store import SessionStore, StoredSession, Take
from optics_framework.common.session_transfer import DriverBinding, MoveSession, Release, SessionState, TransferError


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
        self.template_payloads: dict[str, dict[str, str]] = {}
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
        self.event_queue: asyncio.Queue = asyncio.Queue()
        self.workspace_hash: str | None = None
        self.incarnation: str | None = None
        self.keyword_lock = asyncio.Lock()
        self.template_lock = asyncio.Lock()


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


class StoredDriverBinding(DriverBinding):
    """The store also keeps a local verifier across transfer-key changes. Only the base model travels."""

    local_endpoint: str | None
    endpoint_key_id: str


def resolve_driver_binding(session: Session, store: SessionStore) -> StoredDriverBinding | None:
    """Only one live backend can be identified and strictly reattached by this recipe."""
    drivers = _drivers(session)
    if len(drivers) != 1 or not drivers[0].supports_session_migration:
        return None
    configs = _get_enabled_config_list(session.config, "driver_sources")
    if len(configs) != 1 or len(configs[0]) != 1:
        return None
    driver = drivers[0]
    params = _held_handle(driver)
    if not params:
        return None
    endpoint, device_id = driver.session_location()
    return StoredDriverBinding(name=driver.NAME, params=params, endpoint=store.fingerprint(endpoint), device_id=device_id,
                               local_endpoint=store.fingerprint(endpoint, local=True), endpoint_key_id=store.transfer_key_id())


def _state(session: Session, server_id: str, store: SessionStore) -> dict[str, Any]:
    """The portable data a server needs to resume after the last acknowledged request."""
    binding = resolve_driver_binding(session, store)
    elements = session.elements if isinstance(session.elements, ElementData) else ElementData()
    state = SessionState(
        variables=elements.elements,
        secrets=sorted(elements.secrets),
        modules=session.modules,
        apis=session.apis,
        popup_rules=session.config.popup_rules,
        templates=session.template_payloads.copy(),
        driver=binding,
        pinned_to=server_id if session.driver and not binding else None,
        workspace_hash=session.workspace_hash,
        incarnation=session.incarnation,
    ).model_dump(mode="json", exclude={"pending_events"})
    if binding:
        state["driver"] = binding.model_dump(mode="json")
    return state


def _apply_state(session: Session, state: SessionState) -> None:
    """Make a session this server built, or holds from before, what ``state`` says it is now."""
    session.workspace_hash = state.workspace_hash
    session.incarnation = state.incarnation
    elements = ElementData(elements=state.variables)
    elements.secrets = set(state.secrets)
    session.elements = elements
    session.modules = state.modules
    session.apis = state.apis
    session.config.popup_rules = state.popup_rules
    session.inline_templates.clear()
    session.template_payloads = state.templates
    template_dir = Path(session._session_dir, "restored-templates")
    template_dir.mkdir(exist_ok=True)
    for index, (name, template) in enumerate(state.templates.items()):
        path = template_dir / f"{index}.png"
        path.write_bytes(base64.b64decode(template["data"], validate=True))
        session.inline_templates[name] = str(path)


def _reattach(session: Session, binding: DriverBinding, store: SessionStore, owner: str) -> None:
    """Use the driver's strict attach path, including after transient failures."""
    for driver in _drivers(session):
        if driver.NAME != binding.name:
            continue
        if not driver.supports_session_migration:
            raise OpticsError(Code.E0108, message="The configured driver does not support reattachment.")
        endpoint, _ = driver.session_location()
        store.verify_endpoint(session.session_id, owner, binding.endpoint, endpoint)
        if _held_handle(driver) != binding.params:
            driver.detach()
        driver.reattach(binding.params)
        _, device_id = driver.session_location()
        if binding.device_id is not None and binding.device_id != device_id:
            raise OpticsError(Code.E0108, message="The backend did not confirm the original device ID.")
        session.driver.current_instance = driver
        return
    raise OpticsError(Code.E0102, message=f"The session's {binding.name} driver is no longer in its driver_sources.")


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
        self._gates: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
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
                       recipe: Optional[dict[str, Any]] = None,
                       start_slot: str | None = None) -> str:
        """Creates a new session with a unique ID; with a store, ``recipe`` is the request that other servers rebuild it from."""
        session_id = str(uuid.uuid4())
        session = Session(session_id, config, test_cases, modules, elements, apis, templates, error_definitions)
        self.sessions[session_id] = session
        if self.shared is not None and recipe is not None:
            try:
                state = _state(session, self.server_id, self.shared.store)
                self.shared.store.add(session_id, recipe, state, start_slot=start_slot)
            except BaseException:
                self._close_runtime(session_id, detach=False)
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

    async def publish_event(self, session: Session, event: dict) -> None:
        if self.shared is None:
            await session.event_queue.put(event)
        else:
            try:
                await asyncio.to_thread(self.shared.store.append_event, session.session_id, self.server_id, event)
            except Exception as exc:
                if isinstance(exc, OpticsError) and exc.code == Code.E0107:
                    raise
                internal_logger.warning("Could not publish %s event for session %s: %s", event.get("status"), session.session_id, exc)

    @contextmanager
    def driver_commands(self, sid: str):
        lease = None
        if self.shared:
            store = self.shared.store
            lease = DriverLease(partial(store.require_owner, sid, self.server_id),
                                partial(store.dispatch, sid, self.server_id), partial(self._record_backend, sid))
        token = driver_lease.set(lease)
        try:
            yield
        finally:
            driver_lease.reset(token)

    def _record_backend(self, sid: str) -> None:
        store = self.shared.store
        binding = resolve_driver_binding(self.sessions[sid], store)
        if binding:
            store.record_backend(sid, self.server_id, binding.model_dump(mode="json"))

    async def take(self, session_id: str, *, verify_driver: bool = False) -> Optional[Session]:
        """The session, held for this request until ``give_back``; None when no server has it.

        With a store, this server holds the session's lease and has the session as the store says it is:
        built here when another server started it, and brought up to date when another server served it since.
        """
        shared = self.shared
        if shared is None:
            return self.get_session(session_id)
        async with self._gates.setdefault(session_id, asyncio.Lock()):
            if self._holds.get(session_id):
                if verify_driver:
                    raise TransferError(409, "A request is using this session. Retry import.")
                if session_id not in self.sessions:
                    return None
                if not await asyncio.to_thread(shared.store.renew, session_id, self.server_id):
                    raise OpticsError(Code.E0107, message="The session lease has been lost.")
                session: Optional[Session] = self.sessions[session_id]
            else:
                session = await self._take_up(shared, session_id, verify_driver)
            if session is not None:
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
                await asyncio.to_thread(store.require_owner, session_id, self.server_id)
                return
            try:
                session = self.sessions.get(session_id)
                if session is not None:
                    await self._checkpoint(store, session)
            finally:
                del self._holds[session_id]
                self._renewals.pop(session_id).cancel()

    async def _checkpoint(self, store: SessionStore, session: Session) -> None:
        sid = session.session_id
        try:
            state = await asyncio.to_thread(_state, session, self.server_id, store)
            text = json.dumps(state, sort_keys=True)
            changed = state if text != self._saved.get(sid) else None
            version = await asyncio.to_thread(store.give_back, sid, self.server_id, changed)
            if version is None:
                raise OpticsError(Code.E0107, message="The session lease was lost before the request could be saved.")
        except BaseException:
            self._versions.pop(sid, None)
            await asyncio.to_thread(store.give_back, sid, self.server_id, None)
            raise
        self._versions[sid] = version
        self._saved[sid] = text

    async def _claim(self, store: SessionStore, session_id: str, *, wait: bool = True) -> StoredSession | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.WAIT_S
        while True:
            taken, stored = await asyncio.to_thread(store.take, session_id, self.server_id)
            if taken is Take.MISSING or stored is None:
                if session_id in self.sessions:
                    await asyncio.to_thread(self._close_runtime, session_id, detach=True)  # another server ended it
                return None
            pinned = stored.state.get("pinned_to")
            if pinned and pinned != self.server_id:
                raise OpticsError(Code.E0108, message=f"Session {session_id} runs in the server that started it.")
            if taken is Take.TAKEN:
                return stored
            if not wait or loop.time() >= deadline:
                raise OpticsError(Code.E0107, message=f"Session {session_id} is busy on another server.")
            await asyncio.sleep(0.2)

    async def _take_up(self, shared: Shared, session_id: str, verify_driver: bool) -> Optional[Session]:
        store = shared.store
        stored = await self._claim(store, session_id)
        if stored is None:
            return None
        self._renewals[session_id] = asyncio.create_task(self._renew(store, session_id))
        try:
            with self.driver_commands(session_id):
                session = await asyncio.to_thread(self._bring_up_to_date, shared, stored, verify_driver)
        except BaseException:
            self._renewals.pop(session_id).cancel()
            await asyncio.to_thread(store.give_back, session_id, self.server_id, None)
            raise
        return session

    def _bring_up_to_date(self, shared: Shared, stored: StoredSession, verify_driver: bool = False) -> Session:
        session_id = stored.session_id
        session = self.sessions.get(session_id)
        if session and session.incarnation != stored.state.get("incarnation"):
            self._close_runtime(session_id, detach=True)
            session = None
        if session is None:
            session = self._rebuild(shared, stored)
        elif verify_driver or stored.version != self._versions.get(session_id):
            self._restore(session, stored, shared.store)
        self._versions[session_id] = stored.version
        self._saved[session_id] = json.dumps(stored.state, sort_keys=True)
        return session

    def _rebuild(self, shared: Shared, stored: StoredSession) -> Session:
        parts = shared.rebuild(stored.recipe)
        session = Session(stored.session_id, parts.config, None, parts.modules, parts.elements, parts.apis, parts.templates)
        self.sessions[stored.session_id] = session
        self._restore(session, stored, shared.store)
        internal_logger.info("Took up session %s, which another server served before.", stored.session_id)
        return session

    def _restore(self, session: Session, stored: StoredSession, store: SessionStore) -> None:
        try:
            state = SessionState.model_validate(stored.state)
            if state.driver and (local := stored.state["driver"].get("local_endpoint")):
                state.driver.endpoint = local
            _apply_state(session, state)
            if state.driver:
                _reattach(session, state.driver, store, self.server_id)
        except BaseException as exc:
            # An unreachable device server may recover. A retry must use the same handle.
            self._close_runtime(stored.session_id, detach=True)
            if isinstance(exc, OpticsError) and exc.code == Code.E0102:
                raise TransferError(502, "Could not reattach to the existing driver session.") from exc
            raise

    async def detach(self, sid: str, move: MoveSession | None, key: bytes) -> Release | None:
        shared = self.shared
        if shared is None:
            raise TransferError(409, "Session handoff is available through optics serve.")
        async with self._gates.setdefault(sid, asyncio.Lock()):
            if self._holds.get(sid):
                raise TransferError(409, "A request or stream is using this session.")
            if move is None:
                await asyncio.to_thread(shared.store.export, sid)
                release = None
            else:
                ticket = await asyncio.to_thread(shared.store.depart, sid, move)
                release = Release.sign(key, ticket, move)
            await asyncio.to_thread(self._close_runtime, sid, detach=True)
            return release

    async def _renew(self, store: SessionStore, session_id: str) -> None:
        while True:
            await asyncio.sleep(store.lease_s / 3)
            if not await asyncio.to_thread(store.renew, session_id, self.server_id):
                internal_logger.warning("Lost the lease of session %s; another server may take it up.", session_id)
                return

    def _close_runtime(self, session_id: str, *, detach: bool) -> None:
        session = self.sessions.pop(session_id, None)
        self._versions.pop(session_id, None)
        self._saved.pop(session_id, None)
        if session is None:
            return
        for driver in _drivers(session):
            try:
                if detach:
                    driver.detach()
                else:
                    driver.terminate()
            except Exception as e:
                internal_logger.warning("Failed to release driver %s: %s", driver, e)
        try:
            session.optics.close_element_sources()
        except Exception as e:
            internal_logger.warning("Failed to close the element sources: %s", e)
        session.inline_templates.clear()
        _release(session_id, session._session_dir)

    def _remove_and_close(self, sid: str, idle_version: int | None, incarnation: str | None) -> None:
        removed = self.shared is None or self.shared.store.remove(sid, self.server_id, idle_version, incarnation)
        self._close_runtime(sid, detach=not removed)
        if not removed:
            raise OpticsError(Code.E0107, message="The session changed ownership before termination.")

    def terminate_session(self, session_id: str) -> None:
        """Only the worker that removed the live row may quit its backend."""
        session = self.sessions.get(session_id)
        if session is not None:
            idle_version = None if self._holds.get(session_id) else self._versions.get(session_id)
            self._remove_and_close(session_id, idle_version, session.incarnation)

    def _stop_owned(self, shared: Shared, stored: StoredSession) -> None:
        sid = stored.session_id
        with self.driver_commands(sid):
            try:
                session = self._bring_up_to_date(shared, stored)
            except TransferError as exc:
                if not isinstance(exc.__cause__, BackendSessionGone):
                    raise
            else:
                self._quit_backend(session, stored, shared.store)
        self._remove_and_close(sid, None, stored.state.get("incarnation"))

    def _quit_backend(self, session: Session, stored: StoredSession, store: SessionStore) -> None:
        sid = stored.session_id
        if not stored.state.get("driver"):
            # A new backend may have opened just as its initial lease expired.
            binding = resolve_driver_binding(session, store)
            if not binding:
                return
            store.record_backend(sid, self.server_id, binding.model_dump(mode="json"))
        try:
            store.require_owner(sid, self.server_id)
            session.driver.active_instance.terminate_verified()
        except OpticsError:
            raise
        except Exception as exc:
            raise TransferError(502, "Could not confirm backend termination. Retry stop.") from exc
        finally:
            self._close_runtime(sid, detach=True)

    async def stop(self, sid: str, *, wait: bool = True) -> bool:
        """Claim the row before closing the driver. An explicit stop can discard a dead backend."""
        shared = self.shared
        if shared is None:
            if sid not in self.sessions:
                return False
            await asyncio.to_thread(self.terminate_session, sid)
            return True
        async with self._gates.setdefault(sid, asyncio.Lock()):
            if self._holds.get(sid):
                raise OpticsError(Code.E0107, message="A request is using this session. Retry termination.")
            stored = await self._claim(shared.store, sid, wait=wait)
            if stored is None:
                return False
            renewal = asyncio.create_task(self._renew(shared.store, sid))
            try:
                await asyncio.to_thread(self._stop_owned, shared, stored)
            finally:
                renewal.cancel()
                await asyncio.to_thread(shared.store.give_back, sid, self.server_id, None)
            return True

    def terminate_all(self) -> None:
        """Ends every session as the server stops; one failing to close does not spare the rest.

        With a shared store, a session whose driver session outlives this server is left running for the
        server that takes it up next; only the sessions pinned to this server end.
        """
        for session_id in list(self.sessions):
            try:
                session = self.sessions[session_id]
                if self.shared and self.shared.store.durable and (session.driver is None or resolve_driver_binding(session, self.shared.store)):
                    self._close_runtime(session_id, detach=True)
                else:
                    self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to end session %s on shutdown: %s", session_id, e)
