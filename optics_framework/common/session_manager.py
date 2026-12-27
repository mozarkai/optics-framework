import asyncio
import importlib.util
import os
import shutil
import tempfile
import threading
import uuid
from optics_framework.common.driver_interface import DriverInterface
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional, Sequence
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.audio_recorder import Recorder, SessionAudio, Timeline
from optics_framework.common.factories import AudioSourceFactory, DeviceFactory, SpeechToTextFactory, TextToSpeechFactory
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.idle_devices import IdleDevices
from optics_framework.common.models import TestCaseNode, ElementData, ApiData, ModuleData, TemplateData, ErrorDefinitions
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger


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


def _terminate_drivers(session: "Session") -> None:
    # Every fallback driver, not just the first that answers: a later one may have a browser open.
    for driver in getattr(session.driver, "instances", [session.driver] if session.driver else []):
        try:
            driver.terminate()
        except Exception as e:
            internal_logger.warning("Failed to terminate driver %s: %s", driver, e)


def _end(session: "Session") -> None:
    """End what ``session`` drives and release what it holds; one part that fails does not keep the rest open."""
    session.cancel_event.set()
    # An audio source reads through its driver's link, so it stops before the driver closes that link.
    if session.audio is not None:
        session.audio.close()
    _terminate_drivers(session)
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
            _terminate_drivers(self)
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

    def _artifact_drivers(self) -> Iterator[tuple["Session", DriverInterface, str]]:
        for part in self.devices.values() if self.devices else (self,):
            output_dir = part.config.execution_output_path
            if part.config.remote_caller or not output_dir or part.driver is None:
                continue
            for driver in part.driver.instances:
                if isinstance(driver, DriverInterface):
                    yield part, driver, output_dir

    def _start_driver_artifacts(self, finalizers: list[Callable[[bool], list[Path]]]) -> None:
        for part, driver, output_dir in self._artifact_drivers():
            try:
                finish = part.on_device(driver.start_run_artifacts, output_dir)
            except Exception as exc:
                internal_logger.warning("Could not start run artifacts: %s", exc)
                continue
            if finish is not None:
                finalizers.append(finish)

    async def start_run_artifacts(self, finalizers: list[Callable[[bool], list[Path]]]) -> None:
        await asyncio.to_thread(self._start_driver_artifacts, finalizers)

    def start_run_artifacts_sync(self, finalizers: list[Callable[[bool], list[Path]]]) -> None:
        self._start_driver_artifacts(finalizers)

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


class SessionLimitReached(Exception):
    """A new session would exceed the global or a driver limit."""

    def __init__(self, limit: int, driver: str | None = None) -> None:
        detail = f"driver '{driver}' would exceed its capacity of {limit}" if driver else f"the limit of {limit} sessions is reached"
        super().__init__(detail)
        self.limit = limit
        self.driver = driver


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution."""

    def __init__(self, limit: int = 0):
        self.sessions: Dict[str, Session] = {}
        self._leaving = threading.Lock()
        self.limit = limit  # 0 is no limit
        self.driver_limits: dict[str, int] = {}
        self._driver_use: Counter[str] = Counter()
        # An opening or closing session can hold hardware while absent from self.sessions.
        self._driver_reservations: dict[str, tuple[str, ...]] = {}
        self._opening = 0
        self._ended = 0  # terminate_all calls, so a session that opened across one is ended too
        self._count_lock = threading.Lock()

    def _reserve_opening(self, reservations: dict[str, tuple[str, ...]]) -> int:
        demand = Counter(driver for drivers in reservations.values() for driver in drivers)
        with self._count_lock:
            if self.limit and len(self.sessions) + self._opening >= self.limit:
                raise SessionLimitReached(self.limit)
            for driver, count in sorted(demand.items()):
                limit = self.driver_limits[driver]
                if self._driver_use[driver] + count > limit:
                    raise SessionLimitReached(limit, driver)
            self._driver_use.update(demand)
            self._driver_reservations.update(reservations)
            self._opening += 1
            return self._ended

    def _release_driver_places(self, session_ids: Iterable[str]) -> None:
        with self._count_lock:
            for session_id in session_ids:
                for driver in self._driver_reservations.pop(session_id, ()):
                    self._driver_use[driver] -= 1

    def _limited_drivers(self, config: object) -> tuple[str, ...]:
        enabled = _get_enabled_config_list(config, "driver_sources")
        return tuple(name for item in enabled if self.driver_limits.get(name := next(iter(item)), 0) > 0)

    def _driver_places_for_start(
        self, session_id: str, config: Config, devices: Sequence[str]
    ) -> dict[str, tuple[str, ...]]:
        parts = {f"{session_id}-{name}": config.devices[name] for name in devices} if devices else {session_id: config}
        return {part_id: drivers for part_id, part in parts.items() if (drivers := self._limited_drivers(part))}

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
        """Creates a session with a unique ID; with ``devices``, it holds one session for each of those identifiers.

        With ``left_after_s``, a device that waits is not kept open while the caller sent no call for that long.
        Raises ``SessionLimitReached`` if the start would exceed a capacity limit."""
        session_id = str(uuid.uuid4())
        store = ElementData() if devices and elements is None else elements
        shared = (modules, store, apis, templates, error_definitions, open_devices)
        # The session that holds a run's devices drives none itself, so it records none.
        own_config = config.model_copy(update={"devices": {}, "audio_sources": []}) if devices else config
        reservations = self._driver_places_for_start(session_id, config, devices) if self.driver_limits and open_devices else {}
        ended = self._reserve_opening(reservations)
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
            self._release_driver_places(reservations)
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
        return session_id

    def in_use(self) -> int:
        """Open sessions plus those still opening: the count the limit, readiness and a drain go by."""
        with self._count_lock:
            return len(self.sessions) + self._opening

    def get_session(self, session_id: str) -> Optional[Session]:
        """The session with this ID: one that ``create_session`` made, or the session of one of its devices."""
        found = self.sessions.get(session_id)
        if found is not None:
            return found
        # Copies: a session starts or ends in another thread while this one looks.
        devices = (device for group in list(self.sessions.values()) for device in list(group.devices.values()))  # NOSONAR
        return next((device for device in devices if device.session_id == session_id), None)

    def terminate_session(self, session_id: str) -> None:
        """Ends a session and what it holds. The ID of one device ends that device, and the last device ends the rest."""
        # One call at a time takes a session out: two calls for the devices of one start call cannot each see the other still there.
        with self._leaving:
            session = self.get_session(session_id)
            if session is None:
                _release(session_id, None)
                return
            group = session.group
            whole = session is group or len(group.devices) == 1
            if whole:
                del self.sessions[group.session_id]
            else:
                del group.devices[session.device]
        if not whole:
            group.idle.forget(session.device)
            _end(session)
            self._release_driver_places((session_id,))
            return
        _end_group(group)
        self._release_driver_places([group.session_id, *(device.session_id for device in group.devices.values())])

    def terminate_all(self) -> None:
        """Terminates every session, and each one still opening once it opens; one failing does not spare the rest."""
        with self._count_lock:
            self._ended += 1
        for session_id in list(self.sessions):
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)


def _shared_thing(driver: str, other: str) -> str:
    """Why a device that connected to what ``other`` already uses cannot start, and what to set."""
    if driver == "chrome":
        return f"it connected to the browser profile of {other}; set its own capabilities.profile in the entry of each device"
    return f"the server gave it the phone of {other}; set the udid of its own phone in the entry of each device"
