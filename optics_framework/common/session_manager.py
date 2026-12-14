import asyncio
import contextlib
import base64
import importlib.util
import json
import os
import shutil
import tempfile
import threading
import uuid
from optics_framework.common.driver_interface import DriverInterface
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, NamedTuple, Optional, Sequence
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.audio_recorder import Recorder, SessionAudio, Timeline
from optics_framework.common.factories import AudioSourceFactory, DeviceFactory, SpeechToTextFactory, TextToSpeechFactory
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.idle_devices import IdleDevices
from optics_framework.common.models import (
    TestCaseNode, ElementData, ApiData, ModuleData, TemplateData, ErrorDefinitions, parse_popup_rules,
)
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_store import SessionStore, StoredSession, Take


def _check_module_names(enabled_configs: list[dict[str, Any]], package: str) -> None:
    """Confirm each enabled engine module exists without importing its optional client SDK (used by dry_run)."""
    for item in enabled_configs:
        for name in item:
            if importlib.util.find_spec(f"{package}.{name}") is None:
                raise OpticsError(
                    Code.E0601,
                    message=f"Module '{name}' not found in package '{package}'.",
                )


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


def _device_session(group: "Session", identifier: str, config: Config, shared: tuple) -> "Session":
    """The session of one device of a run: it reads the run's store through its own values and sends no report."""
    modules, store, *rest = shared
    own = store.for_device(identifier, {device: entry.values for device, entry in config.devices.items()})
    try:
        device = Session(f"{group.session_id}-{identifier}", config.for_device(identifier), None, modules, own, *rest, reports=False)
    except OpticsError as error:
        raise OpticsError(error.code, message=f"Device {identifier} did not start", cause=error) from error
    device.group, device.device = group, identifier
    return device


def _drivers(session: "Session") -> list[DriverInterface]:
    # Every fallback driver, not just the first that answers: a later one may have a browser open.
    return list(getattr(session.driver, "instances", [session.driver] if session.driver else []))


def _close_drivers(session: "Session", detach: bool = False) -> None:
    for driver in _drivers(session):
        try:
            if detach:
                driver.detach()
            else:
                driver.terminate()
        except Exception as e:
            internal_logger.warning("Failed to %s driver %s: %s", "detach" if detach else "terminate", driver, e)


def _end(session: "Session", detach: bool = False) -> None:
    """End what ``session`` drives and release what it holds; one part that fails does not keep the rest open.

    With ``detach``, only this server's copy of the session ends: its drivers let go of their driver sessions and
    leave them running for the server that takes the session up."""
    session.cancel_event.set()
    # An audio source reads through its driver's link, so it stops before the driver closes that link.
    if session.audio is not None:
        session.audio.close()
    _close_drivers(session, detach)
    try:
        session.optics.close_element_sources()
    except Exception as e:
        internal_logger.warning("Failed to close the element sources: %s", e)
    try:
        session.event_sdk.send_all_events()
    except Exception as e:
        internal_logger.warning("Failed to flush session events: %s", e)
    session.inline_templates.clear()
    session.optics.drop_engines()
    _release(session.session_id, session._session_dir)


def _end_group(group: "Session") -> None:
    parts = [*group.devices.values(), group]
    for part in parts:
        part.cancel_event.set()
    group.idle.stop()
    for part in parts:
        _end(part)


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
                       open_devices: bool = True,
                       devices: Sequence[str] = (),
                       left_after_s: float = 0) -> str:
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
                 open_devices: bool = True,
                 reports: bool = True):
        self.session_id = session_id
        self.devices: Dict[str, "Session"] = {}
        self.group: "Session" = self
        # A device of a pool run meets the others through this: (point, value, timeout_s) -> every device's value by its name.
        self.meeting: Optional[Callable[[str, Optional[str], float], Dict[str, Optional[str]]]] = None
        self.device: Optional[str] = None
        self.idle = IdleDevices()
        self.cancel_event = threading.Event()
        self.audio: Optional[SessionAudio] = None
        self.driver: Any = None
        self.timeline = Timeline()
        self._session_dir: str = tempfile.mkdtemp(prefix="optics_session_")
        try:
            self._open(config, test_cases, modules, elements, apis, templates, error_definitions, open_devices, reports)
        except BaseException:
            _close_drivers(self)
            _release(session_id, self._session_dir)
            raise

    def on_device(self, call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """``call(*args, **kwargs)``, with no keep-alive command sent to this session's device beside it."""
        with self.group.idle.busy(self.device):
            return call(*args, **kwargs)

    def connect(self, connected: Callable[[], None] = lambda: None) -> None:
        """Start the session of each device of the run, one after the other; the first that cannot start stops the rest.

        ``connected`` is called after each device, when no session is in the middle of its start."""
        got: Dict[tuple[str, str], str] = {}
        for identifier, device in self.devices.items():
            try:
                # As a step does: the first driver of the device that connects is the one in use.
                with self.idle.busy(identifier):
                    thing = device.driver.connect() if device.driver else None
                if thing is not None and got.setdefault(thing, identifier) != identifier:
                    raise OpticsError(Code.E0501, message=_shared_thing(thing[0], got[thing]))
            except Exception as error:
                code = error.code if isinstance(error, OpticsError) else Code.E0102
                raise OpticsError(code, message=f"Device {identifier} did not connect", cause=error) from error
            connected()

    def _case_driver(self) -> DriverInterface:
        instances = self.driver.instances if self.driver else ()
        if len(instances) != 1:
            raise OpticsError(Code.E0501, "case_isolation requires exactly one driver per device.")
        return instances[0]

    def validate_case_isolation(self) -> None:
        for part in self.devices.values() if self.devices else (self,):
            try:
                part._case_driver().validate_case_isolation()
            except OpticsError as error:
                prefix = f"Device {part.device}: " if part.device else ""
                raise OpticsError(Code.E0501, f"{prefix}{error.message}") from error

    def start_isolated_case(self, devices: set[str] | None) -> None:
        parts = (self,) if devices is None else (part for name, part in self.devices.items() if name in devices)
        for part in parts:
            try:
                part.on_device(part._case_driver().start_isolated_case)
            except Exception as error:
                device = f" on device {part.device}" if part.device else ""
                raise OpticsError(
                    Code.E0102, f"Could not start a fresh session for the case{device}",
                    cause=error, meta={"device": part.device} if part.device else None,
                ) from error

    async def start_run_artifacts(self, finalizers: list[Callable[[bool], list[Path]]]) -> None:
        output_dir = self.config.execution_output_path
        if self.config.remote_caller or not output_dir or self.driver is None:
            return
        for driver in self.driver.instances:
            if isinstance(driver, DriverInterface):
                finish = await asyncio.to_thread(driver.start_run_artifacts, output_dir)
                if finish is not None:
                    finalizers.append(finish)

    @staticmethod
    async def finish_run_artifacts(finalizers: list[Callable[[bool], list[Path]]], failed: bool) -> list[Path]:
        paths = []
        for finish in finalizers:
            try:
                paths.extend(await asyncio.to_thread(finish, failed))
            except Exception as exc:
                internal_logger.warning("Could not finalize run artifacts: %s", exc)
        return paths

    def _open(self, config: Config,
              test_cases: Optional[TestCaseNode],
              modules: Optional[ModuleData],
              elements: Optional[ElementData],
              apis: Optional[ApiData],
              templates: Optional[TemplateData],
              error_definitions: Optional[ErrorDefinitions],
              open_devices: bool,
              reports: bool) -> None:
        if config.remote_caller:
            # A remote caller must not choose where the server writes, so its outputs die with the session.
            config.execution_output_path = os.path.join(self._session_dir, "output")
            os.makedirs(config.execution_output_path)
        if config.devices:
            raise OpticsError(
                Code.E0501,
                message=f"A session drives one device, and this config names {', '.join(config.devices)} in its devices block.",
            )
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
        if reports:
            _maybe_setup_junit(config, self.session_id, self.config.execution_output_path)

        if enabled_driver_configs and not open_devices:
            _check_module_names(enabled_driver_configs, DeviceFactory.DEFAULT_PACKAGE)
        self.driver = self.optics.get_driver() if enabled_driver_configs and open_devices else None
        audio_configs = _get_enabled_config_list(self.config, "audio_sources")
        if not open_devices:
            for kind, factory in (("audio_sources", AudioSourceFactory), ("speech_to_text", SpeechToTextFactory), ("text_to_speech", TextToSpeechFactory)):
                _check_module_names(_get_enabled_config_list(self.config, kind), factory.DEFAULT_PACKAGE)
        if audio_configs and open_devices:
            self.audio = SessionAudio(
                AudioSourceFactory.get_sources(audio_configs, self.driver), Recorder(self.config.audio_buffer_s))
        self.event_queue = asyncio.Queue()
        self.keyword_lock = asyncio.Lock()
        self.request_lock = asyncio.Lock()


class SessionParts(NamedTuple):
    """What a session is built from, as the request that started it gave it."""

    config: Config
    modules: Optional[ModuleData]
    elements: Optional[ElementData]
    apis: Optional[ApiData]
    templates: Optional[TemplateData]


class Shared(NamedTuple):
    """The store that ``optics serve`` processes share sessions through, and how one rebuilds a session another started.

    ``rebuild`` gets the session's ID and the recipe its start stored, and returns the session's parts."""

    store: SessionStore
    rebuild: Callable[[str, dict[str, Any]], SessionParts]


def _held_handle(driver: DriverInterface) -> Optional[dict[str, Any]]:
    try:
        return driver.get_reattach_params()
    except OpticsError:
        return None


def _moves(session: Session) -> bool:
    """Whether another server can take the session up: its driver session outlives this server's process.

    A start call with devices stays with its server: its devices keep turns and idle timers in this process.
    So does a session that records sound: its audio sources read this host's hardware into this process's recorder."""
    if session.group.devices or session.audio is not None:
        return False
    # Every driver of the fallback chain, not only the current one: a later one may have opened a browser in this process.
    return all(type(driver).supports_session_migration for driver in _drivers(session))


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
        # A copy: a keyword of another request still running here can change the store while this is saved.
        "variables": {name: list(values) for name, values in dict(elements.elements).items()},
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
    elif state["pinned_to"] is None:
        # The server that saved this ended its driver session (Close And Terminate App), so drop the client held here.
        for driver in _drivers(session):
            if _held_handle(driver):
                driver.detach()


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


async def _outlast(work: asyncio.Future, on_cancel: Callable[[], Awaitable[None]]) -> None:
    """Wait until ``work`` ends, through any number of cancellations; a cancelled request then runs ``on_cancel`` and stays cancelled."""
    try:
        await asyncio.wait({work})  # neither cancels ``work`` nor raises its error: the caller reads the outcome
    except asyncio.CancelledError:
        while not work.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({work})
        await on_cancel()
        raise


class SessionLimitReached(Exception):
    """A new session would pass ``SessionManager.limit``."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"the limit of {limit} sessions is reached")
        self.limit = limit


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution.

    Once it ``share``s a store, every ``optics serve`` process on that store shares its sessions: ``take``
    builds a session that another process started or served last, and ``give_back`` saves what a request changed.
    """

    WAIT_S = 10.0

    def __init__(self, limit: int = 0):
        self.sessions: Dict[str, Session] = {}
        self._leaving = threading.Lock()
        self.limit = limit  # 0 is no limit
        self._opening = 0
        self._ended = 0  # terminate_all calls, so a session that opened across one is ended too
        self._count_lock = threading.Lock()
        self.shared: Optional[Shared] = None
        self.server_id = uuid.uuid4().hex
        self._holds: Dict[str, int] = {}
        self._gates: Dict[str, asyncio.Lock] = {}
        self._versions: Dict[str, int] = {}
        self._saved: Dict[str, str] = {}
        self._renewals: Dict[str, asyncio.Task] = {}
        self._lost: set[str] = set()  # sessions whose lease ran out while this server held them

    def share(self, store: SessionStore, rebuild: Callable[[str, dict[str, Any]], SessionParts]) -> None:
        """Share sessions through ``store``; ``rebuild`` turns the request that started a session back into its parts."""
        self.shared = Shared(store, rebuild)

    def create_session(self, config: Config,
                       test_cases: Optional[TestCaseNode],
                       modules: Optional[ModuleData],
                       elements: Optional[ElementData],
                       apis: Optional[ApiData],
                       templates: Optional[TemplateData] = None,
                       error_definitions: Optional[ErrorDefinitions] = None,
                       open_devices: bool = True,
                       devices: Sequence[str] = (),
                       left_after_s: float = 0,
                       recipe: Optional[dict[str, Any]] = None) -> str:
        """Creates a session with a unique ID; with ``devices``, it holds one session for each of those identifiers.

        With ``left_after_s``, a device that waits is not kept open while the caller sent no call for that long.
        With a store, ``recipe`` is what another server rebuilds the session from.
        Raises ``SessionLimitReached`` when ``limit`` sessions are open."""
        with self._count_lock:
            # sessions still opening hold their place, since building one takes seconds and starts run in threads
            if self.limit and self._counted() + self._opening >= self.limit:
                raise SessionLimitReached(self.limit)
            self._opening += 1
            ended = self._ended
        session_id = str(uuid.uuid4())
        store = ElementData() if devices and elements is None else elements
        shared = (modules, store, apis, templates, error_definitions, open_devices)
        # The session that holds a run's devices drives none itself, so it records none.
        own_config = config.model_copy(update={"devices": {}, "audio_sources": []}) if devices else config
        session: Optional[Session] = None
        try:
            session = Session(session_id, own_config, test_cases, *shared)
            for identifier in devices:
                session.devices[identifier] = _device_session(session, identifier, config, shared)
            session.idle.watch({
                identifier: device.driver.instances if device.driver else () for identifier, device in session.devices.items()
            }, left_after_s)
        except BaseException:
            with self._count_lock:
                self._opening -= 1
            if session is not None:
                _end_group(session)
            raise
        # publish and release in one step, so a concurrent start never counts this session twice; only a whole
        # session is published, so terminate_all never ends half of one that is still being built
        with self._leaving, self._count_lock:
            self.sessions[session_id] = session
            self._opening -= 1
            outlived_shutdown = self._ended != ended
        if outlived_shutdown:
            # a shutdown cancelled the start but not this thread, so nobody else would release the device
            self.terminate_session(session_id)
            raise RuntimeError(f"session {session_id} finished opening after the server shut its sessions down")
        if self.shared is not None and recipe is not None:
            try:
                state = _state(session, self.server_id)
                self.shared.store.add(session_id, recipe, state)
            except BaseException:
                # The start's own failure is the one to report; ending the session here must not need the store.
                with contextlib.suppress(Exception):
                    self.terminate_session(session_id)
                raise
            self._versions[session_id] = 1
            self._saved[session_id] = json.dumps(state, sort_keys=True)
        return session_id

    def in_use(self) -> int:
        """Open sessions plus those still opening: the count the limit, readiness and a drain go by."""
        with self._count_lock:
            return self._counted() + self._opening

    def _counted(self) -> int:
        """The sessions this server must keep: with a store, one that can move counts only while a request holds it."""
        if self.shared is None:
            return len(self.sessions)
        # A copy: a session starts or ends in another thread while this one counts.
        held = list(self.sessions.items())  # NOSONAR
        return sum(1 for session_id, session in held if self._holds.get(session_id) or not _moves(session))

    def get_session(self, session_id: str) -> Optional[Session]:
        """The session with this ID: one that ``create_session`` made, or the session of one of its devices."""
        found = self.sessions.get(session_id)
        if found is not None:
            return found
        # Copies: a session starts or ends in another thread while this one looks.
        devices = (device for group in list(self.sessions.values()) for device in list(group.devices.values()))  # NOSONAR
        return next((device for device in devices if device.session_id == session_id), None)

    def is_open(self, session_id: str) -> bool:
        """Whether the session still exists here or, with a store, on any server."""
        local = self.get_session(session_id)
        if self.shared is None or (local is not None and local.group.devices):
            return local is not None
        return self.shared.store.exists(session_id)

    async def take(self, session_id: str) -> Optional[Session]:
        """The session, held for this request until ``give_back``; None when no server has it.

        With a store, this server holds the session's lease and has the session as the store says it is:
        built here when another server started it, and brought up to date when another server served it since.
        A start call with devices never moves, so its server serves it, and its devices, as without a store.
        """
        shared = self.shared
        local = self.get_session(session_id)
        if shared is None or (local is not None and local.group.devices):
            return local
        async with self._gates.setdefault(session_id, asyncio.Lock()):
            if self._holds.get(session_id):
                if session_id in self._lost:
                    raise OpticsError(Code.E0110, message=f"Session {session_id} lost its lease here; another server may run it now.")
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
        if self.shared is None or session_id not in self._holds:
            return
        async with self._gates.setdefault(session_id, asyncio.Lock()):
            last = self._release_hold(session_id)
            session = self.sessions.get(session_id)
            if session is None:
                if last:
                    self._gates.pop(session_id, None)
                return  # the request ended the session
            if last or session_id not in self._lost:
                try:
                    await self._save(self.shared.store, session_id, session, last)
                except Exception:
                    # Nothing was saved: the next request here takes the store's copy, and the lease goes now, not when it runs out.
                    self._versions.pop(session_id, None)
                    self._saved.pop(session_id, None)
                    if last:
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(self.shared.store.give_back, session_id, self.server_id, None)
                    raise

    def _release_hold(self, session_id: str) -> bool:
        """Drop one hold of the session; True when it was the last, which also stops the lease's renewal."""
        self._holds[session_id] -= 1
        if self._holds[session_id]:
            return False
        del self._holds[session_id]
        renewal = self._renewals.pop(session_id, None)
        if renewal is not None:
            renewal.cancel()
        return True

    async def _save(self, store: SessionStore, session_id: str, session: Session, last: bool) -> None:
        state = await asyncio.to_thread(_state, session, self.server_id)
        text = json.dumps(state, sort_keys=True)
        changed = text != self._saved.get(session_id)
        if last:
            version = await asyncio.to_thread(store.give_back, session_id, self.server_id, state if changed else None)
            self._lost.discard(session_id)
        elif changed:
            # Another request still holds the session; save now, so a change this request reports is not lost with this server.
            version = await asyncio.to_thread(store.save, session_id, self.server_id, state)
        else:
            return
        if version is None:
            internal_logger.warning("Session %s was taken up by another server while this one held it; its last changes here are lost.", session_id)
            # The next request here takes the store's copy, even when no other server saved a newer version.
            self._versions.pop(session_id, None)
            self._saved.pop(session_id, None)
            if not last:
                self._lost.add(session_id)
            if changed:
                raise OpticsError(Code.E0110, message=f"Session {session_id} was taken up by another server; this request's change was not saved.")
            return
        self._versions[session_id] = version
        self._saved[session_id] = text

    async def _take_up(self, shared: Shared, session_id: str) -> Optional[Session]:
        store = shared.store
        stored = await self._wait_for_lease(store, session_id)
        if stored is None:
            return None
        # Renewal runs from the acquisition on: a rebuild that reattaches to a slow server can outlast the lease.
        self._renewals[session_id] = asyncio.create_task(self._renew(store, session_id))
        work = asyncio.ensure_future(asyncio.to_thread(self._bring_up_to_date, shared, stored))
        # The thread goes on building whatever happens to this request: keep the lease and the gate until it ends,
        # so no request here or on another server builds the session beside it.
        await _outlast(work, lambda: self._let_go_of_lease(store, session_id))
        if work.exception() is not None or session_id in self._lost:
            await self._let_go_of_lease(store, session_id)
            if work.exception() is not None:
                raise work.exception()
            raise OpticsError(Code.E0110, message=f"Session {session_id} lost its lease while this server took it up.")
        return work.result()

    async def _wait_for_lease(self, store: SessionStore, session_id: str) -> Optional[StoredSession]:
        """The session as the store has it, once this server holds its lease; None when no server has it."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.WAIT_S
        while True:
            taken, stored = await self._acquire(store, session_id)
            if taken is Take.MISSING or stored is None:
                if session_id in self.sessions:
                    await asyncio.to_thread(self._forget, session_id)  # another server ended it
                return None
            if taken is Take.TAKEN:
                return stored
            if loop.time() >= deadline:
                raise OpticsError(Code.E0110, message=f"Session {session_id} is busy on another server.")
            await asyncio.sleep(0.2)

    async def _acquire(self, store: SessionStore, session_id: str) -> tuple[Take, Optional[StoredSession]]:
        """The store's answer to a take; a take that a cancelled request made gives its lease straight back."""
        work = asyncio.ensure_future(asyncio.to_thread(store.take, session_id, self.server_id))

        async def give_back_a_taken_lease() -> None:
            if work.exception() is None and work.result()[0] is Take.TAKEN:
                await asyncio.to_thread(store.give_back, session_id, self.server_id, None)

        await _outlast(work, give_back_a_taken_lease)
        return work.result()

    async def _let_go_of_lease(self, store: SessionStore, session_id: str) -> None:
        renewal = self._renewals.pop(session_id, None)
        if renewal is not None:
            renewal.cancel()
        self._lost.discard(session_id)
        with contextlib.suppress(Exception):
            await asyncio.to_thread(store.give_back, session_id, self.server_id, None)

    def _bring_up_to_date(self, shared: Shared, stored: StoredSession) -> Session:
        session_id = stored.session_id
        pinned = stored.state["pinned_to"]
        if pinned and pinned != self.server_id:
            raise OpticsError(Code.E0111, message=f"Session {session_id} runs in the server that started it.")
        session = self.sessions.get(session_id)
        if session is None:
            session = self._rebuild(shared, stored)
        elif stored.version != self._versions.get(session_id):
            self._apply_or_end(shared.store, session, stored)
        self._versions[session_id] = stored.version
        self._saved[session_id] = json.dumps(stored.state, sort_keys=True)
        return session

    def _rebuild(self, shared: Shared, stored: StoredSession) -> Session:
        parts = shared.rebuild(stored.session_id, stored.recipe)
        session = Session(stored.session_id, parts.config, None, parts.modules, parts.elements, parts.apis, parts.templates)
        try:
            self._apply_or_end(shared.store, session, stored)
        except BaseException:
            _end(session, detach=True)
            raise
        # Published only once its state applied, so no request finds a half-restored session.
        with self._leaving, self._count_lock:
            self.sessions[stored.session_id] = session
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
        except Exception:
            self._forget(stored.session_id)
            raise

    async def _renew(self, store: SessionStore, session_id: str) -> None:
        while True:
            await asyncio.sleep(store.lease_s / 3)
            try:
                renewed = await asyncio.to_thread(store.renew, session_id, self.server_id)
            except Exception as e:
                internal_logger.warning("Could not renew the lease of session %s: %s", session_id, e)
                renewed = False
            if not renewed:
                # Requests that come here now are refused; one already running finishes, and its saves are refused.
                self._lost.add(session_id)
                internal_logger.warning("Lost the lease of session %s; another server may take it up.", session_id)
                return

    def _forget(self, session_id: str) -> None:
        """Drop this server's copy of a session and leave its driver session running for the server that takes it up."""
        with self._leaving:
            session = self.sessions.pop(session_id, None)
        self._versions.pop(session_id, None)
        self._saved.pop(session_id, None)
        if session is not None:
            _end(session, detach=True)

    def terminate_session(self, session_id: str) -> None:
        """Ends a session and what it holds. The ID of one device ends that device, and the last device ends the rest."""
        # One call at a time takes a session out: two calls for the devices of one start call cannot each see the other still there.
        with self._leaving:
            session = self.get_session(session_id)
            whole = session is None or session is session.group or len(session.group.devices) == 1
            removed, failure = True, None
            if whole:
                removed, failure = self._remove_stored(session.group.session_id if session is not None else session_id)
            if session is None:
                _release(session_id, None)
                return
            group = session.group
            if whole:
                del self.sessions[group.session_id]
            else:
                del group.devices[session.device]
        if not whole:
            group.idle.forget(session.device)
            _end(session)
            return
        if not removed and _moves(group):
            # Another server took the session up meanwhile: its driver session is that server's now.
            _end(group, detach=True)
            raise OpticsError(Code.E0110, message=f"Session {session_id} was taken up by another server, so it was not stopped.")
        _end_group(group)
        if failure is not None:
            raise failure

    def _remove_stored(self, session_id: str) -> tuple[bool, Optional[Exception]]:
        """Take the session out of the store: whether it is out of it, and the error of a store out of reach."""
        self._versions.pop(session_id, None)
        self._saved.pop(session_id, None)
        if self.shared is None:
            return True, None
        try:
            return self.shared.store.remove(session_id, self.server_id), None
        except Exception as e:  # the store is out of reach: end what this server holds all the same
            return True, e

    def terminate_all(self) -> None:
        """Ends every session as the server stops, and each one still opening once it opens; one failing does not spare the rest.

        With a shared store, a session whose driver session outlives this server is left running for the
        server that takes it up next; only the sessions pinned to this server end.
        """
        with self._count_lock:
            self._ended += 1
        for session_id in list(self.sessions):
            try:
                session = self.sessions.get(session_id)
                if self.shared is not None and session is not None and _moves(session):
                    self._forget(session_id)
                else:
                    self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to end session %s on shutdown: %s", session_id, e)


def _shared_thing(driver: str, other: str) -> str:
    """Why a device that connected to what ``other`` already uses cannot start, and what to set."""
    if driver == "chrome":
        return f"it connected to the browser profile of {other}; set its own capabilities.profile in the entry of each device"
    return f"the server gave it the phone of {other}; set the udid of its own phone in the entry of each device"
