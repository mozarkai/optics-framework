import asyncio
import concurrent.futures
import contextvars
import importlib.util
import os
import queue
import shutil
import tempfile
import threading
import time
import uuid
from optics_framework.common.driver_interface import DriverInterface
from abc import ABC, abstractmethod
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, TypeVar
from optics_framework.common.Junit_eventhandler import setup_junit, cleanup_junit
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.factories import DeviceFactory
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.idle_devices import IdleDevices
from optics_framework.common.models import TestCaseNode, ElementData, ApiData, ModuleData, TemplateData, ErrorDefinitions
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.logging_config import internal_logger


def _check_driver_names(enabled_driver_configs: list[dict[str, Any]]) -> None:
    """Confirm each enabled driver module exists without importing its optional client SDK (used by dry_run)."""
    for item in enabled_driver_configs:
        for name in item:
            if importlib.util.find_spec(f"{DeviceFactory.DEFAULT_PACKAGE}.{name}") is None:
                raise OpticsError(
                    Code.E0601,
                    message=f"Module '{name}' not found in package '{DeviceFactory.DEFAULT_PACKAGE}'.",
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
    if session_dir and os.path.exists(session_dir):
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


def _close_drivers_and_sources(session: "Session") -> None:
    """Terminate drivers and close element sources once for ``session``."""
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


def _finalize_session_release(
    session: "Session",
    session_dir: Optional[str],
    *,
    clear_inline: bool = True,
) -> None:
    session.stop_worker()
    session.notify_closed()
    try:
        session.event_sdk.send_all_events()
    except Exception as e:
        internal_logger.warning("Failed to flush session events: %s", e)
    if clear_inline:
        session.inline_templates.clear()
    _release(session.session_id, session_dir)


def _end(session: "Session", *, keep_session_dir: bool = False) -> None:
    """End what ``session`` drives and release what it holds; defer driver teardown only while work runs."""
    should_defer = False
    with session._worker_lock:
        if session._resources_released or session._defer_scheduled:
            return
        session._end_requested = True
        session._keep_dir_on_defer = session._keep_dir_on_defer or keep_session_dir
        if any(not task.done() for task in session._inflight_tasks):
            should_defer = True
        else:
            session._resources_released = True
            session._dir_removed = not keep_session_dir
    if should_defer:
        internal_logger.warning(
            "Session %s still has an active worker thread; skipping driver termination and temp dir removal.",
            session.session_id,
        )
        _finalize_session_release(session, None, clear_inline=False)
        return
    _close_drivers_and_sources(session)
    _finalize_session_release(session, None if keep_session_dir else session._session_dir)
    if session is session.group and not keep_session_dir:
        session._mark_cleanup_complete(dir_removed=True)
    elif session is not session.group:
        session._mark_cleanup_complete(dir_removed=True)


def _end_group(group: "Session") -> None:
    group.idle.stop()
    parts = [*group.devices.values(), group]
    detached = group.detached_quarantined()
    keep_group_dir = any(part.needs_deferred_cleanup() for part in parts) or any(
        part.needs_deferred_cleanup() for part in detached
    )
    for part in parts:
        _end(part, keep_session_dir=keep_group_dir and part is group)
    group._mark_group_end_finished()
    group._maybe_release_group_dir()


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


_T = TypeVar("_T")
_WORKER_STOP = object()
_ALLOW_WHEN_CLOSING: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "optics_allow_when_closing",
    default=False,
)
_ABORT_EVENTS: contextvars.ContextVar[tuple[threading.Event, ...]] = contextvars.ContextVar(
    "optics_abort_events",
    default=(),
)


def _any_aborted(cancel_events: tuple[threading.Event, ...]) -> bool:
    return any(event.is_set() for event in cancel_events)


class SessionConflictError(Exception):
    """Raised when a session is closing, tainted, or still finishing a cancelled worker call."""


class _DriverWorker:
    """Single-worker daemon thread executor isolated per session.

    Using a per-session daemon thread prevents wedged driver calls on one session from
    saturating the event loop's default thread pool or hanging interpreter exit.
    """

    def __init__(self, session_id: str) -> None:
        self._queue: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._stopped = False
        self._thread = threading.Thread(
            target=self._run,
            name=f"optics-driver-{session_id[:8]}",
            daemon=True,
        )
        self._thread.start()

    def submit(self, call: Callable[..., _T], *args: Any, **kwargs: Any) -> concurrent.futures.Future[_T]:
        return self.submit_cancellable(_ABORT_EVENTS.get(), call, *args, **kwargs)

    def submit_cancellable(
        self,
        cancel_events: tuple[threading.Event, ...],
        call: Callable[..., _T],
        *args: Any,
        **kwargs: Any,
    ) -> concurrent.futures.Future[_T]:
        future: concurrent.futures.Future[_T] = concurrent.futures.Future()
        with self._lock:
            if self._stopped:
                future.set_exception(RuntimeError("Session driver worker has stopped"))
                return future
            if _any_aborted(cancel_events):
                future.cancel()
                return future
            ctx = contextvars.copy_context()
            self._queue.put((future, ctx, cancel_events, call, args, kwargs))
        return future

    def stop(self) -> None:
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            self._queue.put(_WORKER_STOP)

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is _WORKER_STOP:
                return
            future, ctx, cancel_events, call, args, kwargs = item
            if _any_aborted(cancel_events) or future.cancelled():
                future.cancel()
                continue
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = ctx.run(call, *args, **kwargs)
            except BaseException as exc:  # NOSONAR - propagate any synchronous worker failure to caller future
                future.set_exception(exc)
            else:
                future.set_result(result)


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
        self.device: Optional[str] = None
        self.idle = IdleDevices()
        self._session_dir: str = tempfile.mkdtemp(prefix="optics_session_")
        try:
            self._open(config, test_cases, modules, elements, apis, templates, error_definitions, open_devices, reports)
        except BaseException:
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
                    raise OpticsError(Code.E0501, message=(
                        f"the server gave it the phone of {got[thing]}; set the udid of its own phone in the entry of each device"))
            except Exception as error:
                code = error.code if isinstance(error, OpticsError) else Code.E0102
                raise OpticsError(code, message=f"Device {identifier} did not connect", cause=error) from error
            connected()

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
            _check_driver_names(enabled_driver_configs)
        self.driver = self.optics.get_driver() if enabled_driver_configs and open_devices else None
        self.event_queue = asyncio.Queue()
        self.keyword_lock = asyncio.Lock()
        self.request_lock = asyncio.Lock()
        self._inflight_tasks: set[asyncio.Task[Any]] = set()
        self._abandoned_tasks: set[asyncio.Task[Any]] = set()
        self._detached_quarantined: set["Session"] = set()
        self._device_closing_tasks: set[asyncio.Task[None]] = set()
        self._closing: bool = False
        self._tainted: bool = False
        self._connect_pending: bool = False
        self._closing_task: Optional[asyncio.Task[None]] = None
        self._close_waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        self._driver_worker: Optional[_DriverWorker] = None
        self._worker_retired: bool = False
        self._end_requested: bool = False
        self._keep_dir_on_defer: bool = False
        self._defer_scheduled: bool = False
        self._resources_released: bool = False
        self._dir_removed: bool = False
        self._group_end_finished: bool = False
        self._cleanup_done = threading.Event()
        self._cleanup_callbacks: list[Callable[[], None]] = []
        self._worker_lock = threading.Lock()

    def add_close_waiter(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        with self._worker_lock:
            self._close_waiters.append((loop, event))

    def remove_close_waiter(self, loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> None:
        with self._worker_lock:
            self._close_waiters = [
                pair for pair in self._close_waiters if pair != (loop, event)
            ]

    def notify_closed(self) -> None:
        with self._worker_lock:
            waiters = list(self._close_waiters)
        for loop, event in waiters:
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass

    def _get_driver_worker(self) -> _DriverWorker:
        with self._worker_lock:
            if self._worker_retired:
                raise RuntimeError("Session driver worker has stopped")
            if self._driver_worker is None:
                self._driver_worker = _DriverWorker(self.session_id)
            return self._driver_worker

    def stop_worker(self) -> None:
        with self._worker_lock:
            self._worker_retired = True
            worker = self._driver_worker
        if worker is not None:
            worker.stop()

    async def run_on_driver_thread(self, call: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        """Execute synchronous driver work on this session's isolated daemon worker thread."""
        cancel_events = _ABORT_EVENTS.get()
        if _any_aborted(cancel_events):
            raise asyncio.CancelledError
        future = self._get_driver_worker().submit_cancellable(cancel_events, call, *args, **kwargs)
        return await asyncio.wrap_future(future, loop=asyncio.get_running_loop())

    def is_closing(self) -> bool:
        return self._closing or self.group._closing

    def has_abandoned_work(self) -> bool:
        return self._tainted or any(not task.done() for task in self._abandoned_tasks)

    def has_active_work(self) -> bool:
        with self._worker_lock:
            return any(not task.done() for task in self._inflight_tasks)

    def needs_deferred_cleanup(self) -> bool:
        with self._worker_lock:
            if self._resources_released and self._dir_removed:
                return False
            return any(not task.done() for task in self._inflight_tasks) or (
                self._end_requested and not self._resources_released
            )

    def has_pending_cleanup(self) -> bool:
        group = self.group
        members = [group, *group.devices.values(), *group.detached_quarantined()]
        if any(member._member_pending_cleanup() for member in members):
            return True
        with group._worker_lock:
            return group._end_requested and not group._dir_removed

    def _member_pending_cleanup(self) -> bool:
        with self._worker_lock:
            return self._end_requested and not (self._resources_released and self._dir_removed)

    def is_quarantined(self) -> bool:
        return self._tainted or self.has_active_work()

    def set_connect_pending(self, pending: bool) -> None:
        self._connect_pending = pending

    def is_connect_pending(self) -> bool:
        return self._connect_pending

    def _mark_group_end_finished(self) -> None:
        with self._worker_lock:
            self._group_end_finished = True

    def _mark_cleanup_complete(self, *, dir_removed: bool) -> None:
        callbacks: list[Callable[[], None]] = []
        with self._worker_lock:
            if dir_removed:
                self._dir_removed = True
                callbacks = list(self._cleanup_callbacks)
                self._cleanup_callbacks.clear()
        if dir_removed:
            self._cleanup_done.set()
            self._run_callbacks(callbacks)

    @staticmethod
    def _run_callbacks(callbacks: list[Callable[[], None]]) -> None:
        for callback in callbacks:
            try:
                callback()
            except Exception as exc:
                internal_logger.debug("Cleanup callback failed: %r", exc)

    def register_cleanup_callback(self, callback: Callable[[], None]) -> None:
        group = self.group
        if not group.has_pending_cleanup():
            callback()
            return
        with group._worker_lock:
            if group._resources_released and group._dir_removed and not any(
                m._member_pending_cleanup() for m in [*group.devices.values(), *group._detached_quarantined]
            ):
                already_done = True
            else:
                group._cleanup_callbacks.append(callback)
                already_done = False
        if already_done:
            callback()

    async def await_deferred_cleanup(self, timeout_s: float = 2.0) -> bool:
        """Wait up to ``timeout_s`` for deferred resource teardown after quarantine."""
        if not self.has_pending_cleanup() and not self._end_requested:
            return True
        return await asyncio.to_thread(self._cleanup_done.wait, max(0.0, timeout_s))

    def _maybe_release_group_dir(self) -> None:
        with self._worker_lock:
            if not self._group_end_finished or not self._resources_released or self._dir_removed:
                return
            members = [*self._detached_quarantined, *self.devices.values()]
        if any(member._member_pending_cleanup() or member.has_active_work() for member in members):
            return
        callbacks: list[Callable[[], None]] = []
        dir_to_remove: Optional[str] = None
        with self._worker_lock:
            if self._dir_removed or not self._resources_released:
                return
            self._dir_removed = True
            dir_to_remove = self._session_dir
            callbacks = list(self._cleanup_callbacks)
            self._cleanup_callbacks.clear()
        if dir_to_remove and os.path.exists(dir_to_remove):
            try:
                shutil.rmtree(dir_to_remove)
            except OSError as exc:
                internal_logger.warning("Failed to remove session directory %s: %s", dir_to_remove, exc)
        self._cleanup_done.set()
        self._run_callbacks(callbacks)

    def _run_deferred_release(self) -> None:
        _close_drivers_and_sources(self)
        with self._worker_lock:
            keep_dir = self._keep_dir_on_defer
            self._resources_released = True
            self._dir_removed = not keep_dir
        _finalize_session_release(self, None if keep_dir else self._session_dir)
        self._mark_cleanup_complete(dir_removed=not keep_dir)
        if keep_dir or self is not self.group:
            self.group._maybe_release_group_dir()

    def _conflict_reason(self) -> str:
        if self.is_closing():
            return f"Session {self.session_id} is closing and no longer accepts new operations."
        if self._tainted:
            return f"Session {self.session_id} is quarantined after a timed-out operation."
        return f"Session {self.session_id} still has a cancelled operation finishing on its device."

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        launch_deferred = False
        with self._worker_lock:
            self._inflight_tasks.discard(task)
            self._abandoned_tasks.discard(task)
            if (
                self._end_requested
                and not self._resources_released
                and not self._defer_scheduled
                and not any(not item.done() for item in self._inflight_tasks)
            ):
                self._defer_scheduled = True
                launch_deferred = True
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                internal_logger.debug("Background session task for %s finished with %r", self.session_id, exc)
        if launch_deferred:
            threading.Thread(
                target=self._run_deferred_release,
                name=f"optics-defer-{self.session_id[:8]}",
                daemon=True,
            ).start()

    def begin_closing(self, *, whole_group: bool = False) -> None:
        self._closing = True
        if whole_group:
            self.group._closing = True
            for device in self.group.devices.values():
                device._closing = True

    def _targets(self, whole_group: bool) -> list["Session"]:
        return [self.group, *self.group.devices.values()] if whole_group else [self]

    def taint(self, *, whole_group: bool = False) -> None:
        for target in self._targets(whole_group):
            target._tainted = True

    def get_closing_task(self) -> Optional[asyncio.Task[None]]:
        return self._closing_task

    def track_detached_quarantined(self, device: "Session") -> None:
        with self._worker_lock:
            self._detached_quarantined.add(device)

    def detached_quarantined(self) -> set["Session"]:
        with self._worker_lock:
            return set(self._detached_quarantined)

    def active_device_closing_tasks(self) -> list[asyncio.Task[None]]:
        tasks: dict[int, asyncio.Task[None]] = {}
        for device in self.group.devices.values():
            if device._closing_task is not None and not device._closing_task.done():
                tasks[id(device._closing_task)] = device._closing_task
        for task in self.group._device_closing_tasks.copy():
            if not task.done():
                tasks[id(task)] = task
        return list(tasks.values())

    def set_closing_task(self, task: Optional[asyncio.Task[None]], *, whole_group: bool = False) -> None:
        for target in self._targets(whole_group):
            if task is None or target._closing_task is None or target._closing_task.done():
                target._closing_task = task
        if task is not None and not whole_group and self is not self.group:
            self.group._device_closing_tasks.add(task)

    def clear_closing_task(self, task: asyncio.Task[None], *, whole_group: bool = False) -> None:
        for target in self._targets(whole_group):
            if target._closing_task is task:
                target._closing_task = None
        self.group._device_closing_tasks.discard(task)

    def _ensure_ready(self, allow: bool) -> None:
        if (not allow and self.is_closing()) or self.has_abandoned_work():
            raise SessionConflictError(self._conflict_reason())

    async def _acquire_and_ensure_ready(self, lock: asyncio.Lock, allow: bool) -> None:
        self._ensure_ready(allow)
        await lock.acquire()
        try:
            self._ensure_ready(allow)
        except BaseException:
            lock.release()
            raise

    def _finish_locked_task(
        self,
        lock: asyncio.Lock,
        task_holder: list[asyncio.Task[_T]],
        token: Optional[contextvars.Token[bool]],
        abort_token: contextvars.Token[tuple[threading.Event, ...]],
        tracked: Sequence["Session"],
    ) -> None:
        if token is not None:
            _ALLOW_WHEN_CLOSING.reset(token)
        _ABORT_EVENTS.reset(abort_token)
        if task_holder:
            for target in tracked:
                target._abandoned_tasks.discard(task_holder[0])
        lock.release()

    def _mark_abandoned(
        self,
        abort_event: threading.Event,
        task: asyncio.Task[_T],
        on_cancel: Optional[Callable[[], None]],
        tracked: Sequence["Session"],
    ) -> None:
        abort_event.set()
        if not task.done():
            for target in tracked:
                target._abandoned_tasks.add(task)
        if on_cancel is not None:
            on_cancel()

    async def run_locked(
        self,
        lock: asyncio.Lock,
        work: Callable[[threading.Event], Awaitable[_T]],
        *,
        allow_when_closing: bool = False,
        on_cancel: Optional[Callable[[], None]] = None,
        also_track: Sequence["Session"] = (),
    ) -> _T:
        """Acquire ``lock`` cancellably, then run ``work`` in a shielded tracked task that retains lock ownership."""
        allow = allow_when_closing or _ALLOW_WHEN_CLOSING.get()
        await self._acquire_and_ensure_ready(lock, allow)

        abort_event = threading.Event()
        task_holder: list[asyncio.Task[_T]] = []
        tracked = [self, *also_track]

        async def _guarded_work() -> _T:
            token = _ALLOW_WHEN_CLOSING.set(True) if allow else None
            abort_token = _ABORT_EVENTS.set((*_ABORT_EVENTS.get(), abort_event))
            try:
                return await work(abort_event)
            finally:
                self._finish_locked_task(lock, task_holder, token, abort_token, tracked)

        try:
            task = asyncio.create_task(_guarded_work())
        except BaseException:
            lock.release()
            raise

        task_holder.append(task)
        for target in tracked:
            target._inflight_tasks.add(task)
            target_ref = target
            task.add_done_callback(target_ref._on_task_done)

        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            self._mark_abandoned(abort_event, task, on_cancel, tracked)
            raise

    async def await_inflight(self, timeout_s: float, *, include_group: bool = False) -> bool:
        """Wait up to ``timeout_s`` for active tasks on this session (or group); taint any that remain."""
        return await await_sessions_inflight(self._targets(include_group), timeout_s)


async def await_sessions_inflight(targets: Sequence[Session], timeout_s: float) -> bool:
    """Wait up to one shared ``timeout_s`` deadline for active tasks across ``targets``; taint unfinished sessions."""
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        pending = {
            task
            for target in targets
            for task in target._inflight_tasks.copy()
            if not task.done()
        }
        if not pending:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.wait(pending, timeout=remaining)

    settled = True
    for target in targets:
        if any(not task.done() for task in target._inflight_tasks.copy()):
            target._tainted = True
            settled = False
    return settled


class SessionLimitReached(Exception):
    """A new session would pass ``SessionManager.limit``."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"the limit of {limit} sessions is reached")
        self.limit = limit


class SessionManager(SessionHandler):
    """Manages sessions in memory for both local and hosted execution."""

    def __init__(self, limit: int = 0):
        self.sessions: Dict[str, Session] = {}
        self._leaving = threading.Lock()
        self.limit = limit  # 0 is no limit
        self._opening = 0
        self._ended = 0  # terminate_all calls, so a session that opened across one is ended too
        self._count_lock = threading.Lock()
        self._terminating: set[str] = set()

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
        Raises ``SessionLimitReached`` when ``limit`` sessions are open."""
        with self._count_lock:
            # sessions still opening hold their place, since building one takes seconds and starts run in threads
            if self.limit and len(self.sessions) + self._opening >= self.limit:
                raise SessionLimitReached(self.limit)
            self._opening += 1
            ended = self._ended
        session_id = str(uuid.uuid4())
        store = ElementData() if devices and elements is None else elements
        shared = (modules, store, apis, templates, error_definitions, open_devices)
        own_config = config.model_copy(update={"devices": {}}) if devices else config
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
        quarantined_partial = False
        ending_ids: tuple[str, ...] = ()
        with self._leaving:
            session = self.get_session(session_id)
            if session is None:
                if session_id in self._terminating:
                    return
                _release(session_id, None)
                return
            group = session.group
            whole = session is group or len(group.devices) == 1
            if whole:
                self.sessions.pop(group.session_id, None)
                ending_ids = (group.session_id, session.session_id)
            else:
                del group.devices[session.device]
                ending_ids = (session.session_id,)
                quarantined_partial = session.is_quarantined()
                if quarantined_partial:
                    group.track_detached_quarantined(session)
            self._terminating.update(ending_ids)
        try:
            if not whole:
                group.idle.forget(session.device, wait=not quarantined_partial)
                _end(session)
                return
            _end_group(group)
        finally:
            with self._leaving:
                self._terminating.difference_update(ending_ids)

    def terminate_all(self) -> None:
        """Terminates every session, and each one still opening once it opens; one failing does not spare the rest."""
        with self._count_lock:
            self._ended += 1
        for session_id in list(self.sessions):
            try:
                self.terminate_session(session_id)
            except Exception as e:
                internal_logger.warning("Failed to terminate session %s on shutdown: %s", session_id, e)
