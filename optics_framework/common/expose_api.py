import base64
import csv
import io
import json
import os
import re
import shutil
import tempfile
import uuid
import inspect
import asyncio
import concurrent.futures
import time
import warnings
import hashlib
import math
import threading
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Annotated, Literal, Optional, Dict, Any, List, cast, Callable, Tuple, NamedTuple, TypeVar, Coroutine
from fastapi import FastAPI, HTTPException, Query, Body, Depends, Request
from fastapi import status
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_serializer
from sse_starlette.sse import EventSourceResponse
from optics_framework.common.session_manager import (
    SessionManager,
    Session,
    SessionLimitReached,
    SessionConflictError,
    await_sessions_inflight,
)
from optics_framework.common.models import ApiData, ElementData, ModuleData, parse_popup_rules
from optics_framework.common.execution import (
    ExecutionEngine,
    ExecutionParams,
)
from optics_framework.common.logging_config import (
    holding_logs_for_secret, internal_logger, mask_secrets, reconfigure_logging, redact_secret_values, use_secrets,
)
from optics_framework.common.http_guard import add_http_guards, current_caller
from optics_framework.common.server_metrics import add_metrics, observe_keyword
from optics_framework.common.server_ops import ServerState, add_probes, max_sessions, session_limit_reached
from optics_framework.common.image_decode import image_size
from optics_framework.common import fallback, locator_routes
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.config_handler import DependencyConfig, config_from, env_names
from optics_framework.common.caller_policy import (
    refuse_local_capabilities,
    refuse_remote_endpoint,
    refuse_tn3270_remote_target,
)
from optics_framework.common.runner.data_reader import csv_rows, elements_from_rows, modules_from_rows
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.common.runner.keyword_register import keyword_not_found
from optics_framework.common import utils
from optics_framework.common.utils import _is_list_type, encode_numpy_to_base64, env_number, redact_url
from optics_framework.api import Verifier
from optics_framework.api.keywords import KEYWORD_SOURCES, build_keywords
from optics_framework.api.flow_control import reads_environment
from optics_framework.helper import builder
from optics_framework.helper.execute import discover_templates
from optics_framework.helper.version import VERSION

_T = TypeVar("_T")
session_manager = SessionManager()
_launches: set[asyncio.Future] = set()  # app launches still running, which shutdown must outlast
_stops: set[asyncio.Future] = set()  # DELETE and abort-cleanup tasks still running
_teardowns: dict[str, set[asyncio.Task[None]]] = {}
_teardown_groups: dict[str, str] = {}
_deferred_cleanups: dict[str, set[asyncio.Future[None]]] = {}
_LIFECYCLE_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="optics-lifecycle",
)
ENV_SETTLE_TIMEOUT_S = "OPTICS_SERVE_SETTLE_TIMEOUT_S"
DEFAULT_SETTLE_TIMEOUT_S = 10.0
_SESSION_CONFLICT_DETAIL = "Session is closing or still finishing a previous operation"


def _settle_timeout_s() -> float:
    """Seconds DELETE /stop and shutdown wait for active driver work before quarantining."""
    raw = os.environ.get(ENV_SETTLE_TIMEOUT_S, "").strip()
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = env_number(ENV_SETTLE_TIMEOUT_S, DEFAULT_SETTLE_TIMEOUT_S)
        if not math.isfinite(parsed):
            raise OpticsError(
                Code.E0501,
                f"{ENV_SETTLE_TIMEOUT_S} must be a finite number, not {raw!r}",
            )
    value = env_number(ENV_SETTLE_TIMEOUT_S, DEFAULT_SETTLE_TIMEOUT_S)
    if not math.isfinite(value):
        raise OpticsError(
            Code.E0501,
            f"{ENV_SETTLE_TIMEOUT_S} must be a finite number, not {value!r}",
        )
    return max(0.0, value)


async def _run_lifecycle(call: Callable[..., _T], *args: Any) -> _T:
    """Run blocking session teardown outside the default thread pool."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_LIFECYCLE_EXECUTOR, call, *args)


def _on_launch_done(fut: asyncio.Future) -> None:
    _launches.discard(fut)
    if not fut.cancelled():
        fut.exception()


def _retrieve_future_exception(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        fut.exception()


def _teardown_timeout_s(deadline: float, settle_s: float) -> float:
    remaining = max(0.0, deadline - time.monotonic())
    floor = min(settle_s, 0.1) if settle_s > 0 else 0.05
    return max(remaining, floor)


def _on_stop_done(fut: asyncio.Future[Any]) -> None:
    _stops.discard(fut)
    _retrieve_future_exception(fut)


def _spawn_cleanup(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """Schedule cleanup work and ensure any late exception is always retrieved."""
    task = asyncio.create_task(coro)
    task.add_done_callback(_retrieve_future_exception)
    return task


def _spawn_stop(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """Schedule stop cleanup tracked by lifespan shutdown."""
    task = asyncio.create_task(coro)
    _stops.add(task)
    task.add_done_callback(_on_stop_done)
    return task


@asynccontextmanager
async def _end_sessions_on_shutdown(_app: FastAPI):
    """Releases remote browsers and devices now instead of at their provider's idle timeout."""
    _max_sessions_per_caller()  # a bad limit stops optics serve at start, not at its first session start
    _settle_timeout_s()
    session_manager.limit = max_sessions()
    try:
        yield
    finally:
        settle_s = _settle_timeout_s()
        deadline = time.monotonic() + settle_s
        for active in session_manager.sessions.copy().values():
            active.begin_closing(whole_group=True)
        pending_launches = [fut for fut in _launches if not fut.done()]
        if pending_launches:
            _, still_launching = await asyncio.wait(
                pending_launches,
                timeout=max(0.0, deadline - time.monotonic()),
            )
            if still_launching:
                internal_logger.warning("Timed out waiting for app launches during shutdown")
        targets = [
            part
            for active in session_manager.sessions.copy().values()
            for part in (active, *active.devices.values())
        ]
        if targets:
            for active in targets:
                active.begin_closing(whole_group=True)
            settled = await await_sessions_inflight(targets, max(0.0, deadline - time.monotonic()))
            if not settled:
                internal_logger.warning("Timed out waiting for in-flight session tasks during shutdown")
        active_stops = [fut for fut in _stops if not fut.done()]
        all_task = asyncio.ensure_future(_run_lifecycle(session_manager.terminate_all))
        all_task.add_done_callback(_retrieve_future_exception)
        _, still_tearing_down = await asyncio.wait(
            [*active_stops, all_task],
            timeout=_teardown_timeout_s(deadline, settle_s),
        )
        if still_tearing_down:
            internal_logger.warning("Timed out waiting for session teardown during shutdown")


def _note_client(request: Request) -> None:
    """A request that names a session shows that its client is there, so the devices of its start call stay open."""
    session = session_manager.get_session(request.path_params.get("session_id", ""))
    if session is not None:
        session.group.idle.asked()


app = FastAPI(title="Optics Framework API", version="1.0", lifespan=_end_sessions_on_shutdown, dependencies=[Depends(_note_client)])

# --- API / HTTP messages ---
SESSION_NOT_FOUND = "Session not found"
MSG_ONLY_KEYWORD_MODE_SUPPORTED = "Only keyword mode with a keyword is supported"
MSG_INVALID_KEYWORD_REQUEST = "Invalid mode, missing keyword, or invalid template image"
MSG_KEYWORD_FAILED = "Keyword execution failed"
MSG_INVALID_API_DATA = "Invalid api_data:"
MSG_SESSION_CREATION_FAILED = "Session creation failed:"
MSG_EXECUTION_FAILED = "Execution failed:"
MSG_INVALID_BASE64_IMAGE = "Invalid base64 image data:"

# --- Execution / request ---
MODE_KEYWORD = "keyword"
RUNNER_TYPE_KEYWORD = "keyword"
STATUS_RUNNING = "RUNNING"
STATUS_SUCCESS = "SUCCESS"
STATUS_FAIL = "FAIL"
STATUS_HEARTBEAT = "HEARTBEAT"
STATUS_ERROR = "ERROR"
STATUS_CANCELLED = "CANCELLED"
KEYWORD_LAUNCH_APP = "launch_app"
KEYWORD_CLOSE_AND_TERMINATE_APP = "close_and_terminate_app"
KEY_RESULT = "result"
EXECUTION_ID_HEARTBEAT = "heartbeat"
EXECUTION_ID_UNKNOWN = "unknown"

# --- Config / dependency keys ---
SOURCE_APPIUM = "appium"
KEY_DRIVER_SOURCES = "driver_sources"
KEY_ELEMENTS_SOURCES = "elements_sources"
KEY_TEXT_DETECTION = "text_detection"
KEY_IMAGE_DETECTION = "image_detection"
KEY_API = "api"
KEY_ENABLED = "enabled"
KEY_URL = "url"
KEY_CAPABILITIES = "capabilities"

# --- Response / workspace keys ---
KEY_SCREENSHOT = "screenshot"
KEY_ELEMENTS = "elements"
KEY_SOURCE = "source"
KEY_SOURCE_TIMESTAMP = "sourceTimestamp"
KEY_SCREENSHOT_FAILED = "screenshotFailed"
KEY_TYPE = "type"
KEY_MESSAGE = "message"
KEY_TIMESTAMP = "timestamp"
KEY_DATA = "data"
STATUS_CREATED = "created"
STATUS_STARTED = "started"
STATUS_TERMINATED = "terminated"
STATUS_OK = "ok"
WORKSPACE_TYPE_HEARTBEAT = "heartbeat"
WORKSPACE_TYPE_ERROR = "error"

# --- Other ---
HEALTH_STATUS_RUNNING = "Optics Framework API is running"
LOG_LEVEL_DEBUG = "DEBUG"
TEMPLATE_EXT_PNG = ".png"
TEMP_DIR_PREFIX = "optics_request_"
PARAM_FILTER_CONFIG = "filter_config"
DATA_URL_PREFIX = "data:"
BASE64_SEPARATOR = ";base64,"

add_http_guards(app)
app.include_router(builder.router)
add_metrics(app, lambda: len(session_manager.sessions), VERSION)
server_state = ServerState(session_manager.in_use, lambda: session_manager.limit)
add_probes(app, server_state)


class AppiumUpdateRequest(BaseModel):
    """
    Request model for updating Appium session configuration.
    """

    session_id: str
    url: str
    capabilities: Dict[str, Any]


class ExecuteRequest(BaseModel):
    """
    Request model for executing a keyword or test case.
    Supports both positional and named parameters with fallback support.
    Optional template_images allows inline template images for vision-based
    keywords (e.g. Press Element with an image): keys are logical names,
    values are base64-encoded image bytes (raw base64 or data URL).
    """

    mode: str
    test_case: Optional[str] = None
    keyword: Optional[str] = None
    params: List[str | List[str]] | Dict[str, str | List[str]] = []
    template_images: Optional[Dict[str, str]] = None


class PopupRulesUpdate(BaseModel):
    """Request model for replacing a running session's popup rules."""

    popup_rules: List[Dict[str, Any]] = []


class SessionModulesUpdate(BaseModel):
    """Request model for replacing the modules a running session can run, such as the one a popup rule runs."""

    modules_csv: Optional[str] = ""
    elements_csv: str = ""


class AppiumSettingsUpdate(BaseModel):
    """Request model for changing Appium settings of a running session."""

    settings: Dict[str, Any]


class TemplateUploadRequest(BaseModel):
    """Request model for uploading a template image to a session."""

    name: str
    image_base64: str


class StartedDevice(BaseModel):
    """The session of one device of a start call's ``devices`` block."""

    session_id: str
    driver_id: Optional[str] = None


class SessionResponse(BaseModel):
    """
    Response model for session creation.
    """

    session_id: str
    driver_id: Optional[str] = None
    status: str = STATUS_CREATED
    devices: Optional[Dict[str, StartedDevice]] = None

    # No return type: with one, the OpenAPI schema of the reply is a plain object without its fields.
    @model_serializer(mode="wrap")
    def _as_before_without_devices(self, handler):
        """A start call without a devices block gets the reply it always got, with no ``devices`` key."""
        data = handler(self)
        if self.devices is None:
            del data["devices"]
        return data


class ExecutionResponse(BaseModel):
    """
    Response model for execution results.

    ``data`` normally carries ``{"result": <value>}``. When AI self-heal recovered the
    keyword, it instead carries ``{"result": <value>, "healed": true, "heal_summary":
    <str>, "suggested_steps": [{"keyword": <str>, "params": [<str>, ...]}, ...]}``.
    ``suggested_steps`` is the clean, replayable recovery sequence — the steps a caller
    can persist to reproduce the recovery without relying on self-heal next time.
    """

    execution_id: str
    status: str = STATUS_STARTED
    data: Optional[Dict[str, Any]] = None


class TerminationResponse(BaseModel):
    """
    Response model for session termination.
    """

    status: str = STATUS_TERMINATED


class ExecutionEvent(BaseModel):
    """
    Event model for execution status updates.
    """

    execution_id: str
    status: str
    message: Optional[str] = None


class HealthCheckResponse(BaseModel):
    status: str
    version: str


class KeywordParameter(BaseModel):
    name: str
    type: str
    default: Any = None
    required: bool = False
    variadic: bool = False


class KeywordInfo(BaseModel):
    keyword: str
    keyword_slug: str
    description: str
    parameters: List[KeywordParameter]
    # Lets a client offer store_as only where there is a value to keep.
    returns: bool = True
    deprecated: bool = False


def _humanize_keyword(name: str) -> str:
    """Convert a snake_case method name into a human-friendly title.

    Examples:
      press_element -> Press Element
      get_driver_session_id -> Get Driver Session Id
    """
    # Replace underscores with spaces, split on spaces and capitalize each word
    parts = [p for p in name.replace("_", " ").split(" ") if p]
    return " ".join(p.capitalize() for p in parts)


def _make_dependency_entry(name: str, cfg: Any, top_level_url: Optional[str] = None, top_level_capabilities: Optional[Dict[str, Any]] = None) -> Dict[str, DependencyConfig]:
    """Create a dependency mapping {name: DependencyConfig} from cfg which may be None, bool, or dict.

    This helper centralizes the conversion logic so callers (including SessionConfig._normalize_item)
    can remain small and simpler to analyze.
    """
    # Default values
    enabled = True
    url: Optional[str] = top_level_url if name == SOURCE_APPIUM else None
    capabilities: Dict[str, Any] = top_level_capabilities or {}

    if cfg is None:
        # keep defaults: enabled=True
        pass
    elif isinstance(cfg, bool):
        enabled = cfg
    elif isinstance(cfg, dict):
        enabled = cfg.get(KEY_ENABLED, True)
        url = cfg.get(KEY_URL) or (top_level_url if name == SOURCE_APPIUM else None)
        capabilities = cast(Dict[str, Any], cfg.get(KEY_CAPABILITIES)) if isinstance(cfg.get(KEY_CAPABILITIES), dict) else (top_level_capabilities or {})
    else:
        # Unknown scalar -> keep enabled True and defaults
        pass

    _refuse_server_side_reads(name, url, capabilities, enabled)
    return {name: DependencyConfig(enabled=enabled, url=url, capabilities=capabilities)}


server_reads_allowed = False
ENV_BLE_SERIALS = "OPTICS_BLE_SERIALS"
_WS_ENDPOINTS = frozenset({"playwright"})


def _refuse_env_references(name: str, url: str | None, capabilities: dict[str, Any]) -> None:
    """A remote caller must not choose which server env var is read and where it is sent."""
    headers = capabilities.get("headers")
    values = [url, *(headers.values() if isinstance(headers, dict) else [])]
    if any(env_names(str(value)) for value in values if value):
        raise OpticsError(Code.E0501, f"{name}: $NAME references are only read from a project's config.yaml; send the value")


def _refuse_tn3270_remote(name: str, url: str | None, capabilities: dict[str, Any], enabled: bool) -> None:
    if name != "tn3270" or not enabled:
        return
    refuse_tn3270_remote_target(url, capabilities, resolve_dns=False)


def _refuse_remote_endpoint(name: str, url: str | None, enabled: bool) -> None:
    if not enabled or not url or name == "tn3270":
        return
    refuse_remote_endpoint(name, str(url), allow_ws=name in _WS_ENDPOINTS)


def _refuse_unknown_dongle(capabilities: dict[str, Any], enabled: bool) -> None:
    """Any CP210x or CH340 device looks like an ESP32 board, so a remote session opens only one the server lists."""
    if "port" in capabilities:
        raise OpticsError(Code.E0501, "ble: a remote session names the dongle by its serial, not a port")
    if not enabled:
        return
    listed = {serial.strip() for serial in os.environ.get(ENV_BLE_SERIALS, "").split(",") if serial.strip()}
    serial = capabilities.get("serial")
    if serial is None or str(serial) not in listed:
        raise OpticsError(Code.E0501, f"ble: a remote session names a board by a USB serial the server lists in {ENV_BLE_SERIALS}")


def _refuse_server_side_reads(name: str, url: str | None, capabilities: dict[str, Any], enabled: bool = True) -> None:
    """Refuse caller values that would make the server read its own environment or files."""
    _refuse_env_references(name, url, capabilities)
    storage_state = capabilities.get("storage_state")
    if storage_state is not None and not isinstance(storage_state, dict):
        # A path would let a remote caller load any server file into the browser.
        raise OpticsError(Code.E0501, f"{name}: storage_state must be sent as the state object, not a file path")
    if "user_data_dir" in capabilities:
        raise OpticsError(Code.E0501, f"{name}: user_data_dir is read only from a project's config.yaml")
    if "credentials_path" in capabilities:
        raise OpticsError(Code.E0501, f"{name}: credentials_path is read only from a project's config.yaml")
    if server_reads_allowed:
        return
    if name == "ble":
        _refuse_unknown_dongle(capabilities, enabled)
    if name == "usb_screenshot" and enabled:
        raise OpticsError(Code.E0501, f"{name}: a remote session cannot read a device attached to the server; use a stdio MCP server")
    if name == "camera_screenshot" and (url or capabilities.get("url") or "camera_index" in capabilities):
        # The server would fetch any address, or open any of its own cameras, that the caller names.
        raise OpticsError(
            Code.E0501,
            f"{name}: a remote session reads the camera the server sets in WEBCAM_SCREENSHOT_URL",
            hint="Leave out camera_index and url to use the server's camera, or use a stdio MCP server on the machine the camera is plugged into.",
        )
    if name == "playwright" and {"app", "args", "env"} & capabilities.keys():
        # The server would start a program of its own disk, with arguments and environment the caller picks.
        raise OpticsError(Code.E0501, f"{name}: an Electron app works only through a local stdio MCP server or a project's config.yaml")
    if "profile" in capabilities:
        # A host profile carries the server owner's sign-ins, so only a local stdio client may use one.
        raise OpticsError(Code.E0501, f"{name}: a browser profile works only through a local stdio MCP server")
    _refuse_tn3270_remote(name, url, capabilities, enabled)
    _refuse_remote_endpoint(name, url, enabled)
    refuse_local_capabilities(name, capabilities)


def _loggable(sources: dict[str, list[dict[str, DependencyConfig]]]) -> dict:
    """Session sources for the log, with urls cut to scheme and host, header values, storage_state and secret-named values masked."""
    def redacted(dependency: DependencyConfig) -> dict:
        data = redact_secret_values(dependency.model_dump())
        if data["url"]:
            data["url"] = redact_url(data["url"])
        headers = data["capabilities"].get("headers")
        if isinstance(headers, dict):
            data["capabilities"]["headers"] = dict.fromkeys(headers, "***")
        if "storage_state" in data["capabilities"]:
            # The state object carries live session cookies and tokens.
            data["capabilities"]["storage_state"] = "***"
        return data

    return {
        kind: [{name: redacted(dependency) for name, dependency in entry.items()} for entry in entries]
        for kind, entries in sources.items()
    }

_SourceList = List[str | Dict[str, Any]]
SOURCE_KINDS = (KEY_DRIVER_SOURCES, KEY_ELEMENTS_SOURCES, KEY_TEXT_DETECTION, KEY_IMAGE_DETECTION)


class DeviceSources(BaseModel):
    """One device of a start call's ``devices`` block: its own sources, as a config.yaml entry lists them, and its values."""
    model_config = ConfigDict(extra="forbid")

    driver_sources: _SourceList
    elements_sources: Optional[_SourceList] = None
    text_detection: Optional[_SourceList] = None
    image_detection: Optional[_SourceList] = None
    permissions: Optional[Dict[str, Literal["allow", "deny"]]] = None
    popup_rules: Optional[List[Dict[str, Any]]] = None
    values: Dict[str, str] = {}  # sent as they are: no $NAME in them is read from the server


class SessionConfig(BaseModel):
    """
    Configuration for starting a new Optics session.

    This model accepts two formats for source lists:
    - Deprecated simple format: list of strings, e.g. ["appium", "selenium"]
    - New detailed format: list of dicts, e.g. [{"appium": {"enabled": True, "url": "...", "capabilities": {...}}}]

    Use `normalize_sources()` to convert entries into a consistent list of
    {name: DependencyConfig} mappings used by the server internals.

    ``ai_self_heal`` / ``llm_provider`` / ``llm_model`` are optional per-session
    self-heal overrides, kept as flat scalars (not a nested llm_models block) so no LLM
    credentials ride the request body. See ``_resolve_self_heal_settings`` for their
    per-field precedence over the service-level env-var defaults.
    """
    driver_sources: List[str | Dict[str, Any]] = []
    elements_sources: List[str | Dict[str, Any]] = []
    text_detection: List[str | Dict[str, Any]] = []
    image_detection: List[str | Dict[str, Any]] = []
    ai_self_heal: Optional[bool] = None
    llm_provider: Optional[str] = None
    llm_model: Optional[str] = None
    project_path: Optional[str] = None
    appium_url: Optional[str] = None
    appium_config: Optional[Dict[str, Any]] = None
    strict_element_match: Optional[bool] = None
    ocr_while_waiting: Optional[bool] = None
    popup_rules: List[Dict[str, Any]] = []
    modules_csv: str = ""  # module_name,module_step,param_n rows, for a popup rule that runs a module
    elements_csv: str = ""  # Element_Name,Element_ID rows those modules name
    permissions: Dict[str, Literal["allow", "deny"]] = {}  # Android only, applied as the session starts
    api_data: Optional[Dict[str, Any]] = None  # Inline API definitions only; file path not supported in REST
    devices: Dict[str, DeviceSources] = {}  # one session for each device; the sessions share one store of ${name} values

    @field_validator("devices", mode="before")
    @classmethod
    def _only_a_devices_block(cls, value: Any) -> Any:
        return value if isinstance(value, dict) else {}

    def _normalize_item(self, item: str | Dict[str, Any], top_level_url: Optional[str] = None, top_level_capabilities: Optional[Dict[str, Any]] = None) -> Dict[str, DependencyConfig]:
        """Normalize a single source item into {name: DependencyConfig}.

        - If item is a string, return {item: DependencyConfig(enabled=True)}.
        - If item is a dict like {name: {...}}, map inner dict to DependencyConfig.
        - For 'appium' string entries, prefer top-level appium_url/appium_config when present.
        """
        if isinstance(item, str):
            return _make_dependency_entry(item, None, top_level_url=top_level_url, top_level_capabilities=top_level_capabilities)

        if isinstance(item, dict):
            # Expect single key mapping name -> config
            name = next(iter(item.keys()))
            cfg = item[name]
            return _make_dependency_entry(name, cfg, top_level_url=top_level_url, top_level_capabilities=top_level_capabilities)

        # Fallback
        raise ValueError(f"Unsupported source item type: {type(item)}")

    def normalize_sources(self) -> Dict[str, List[Dict[str, DependencyConfig]]]:
        """Return normalized driver/elements/text/image source lists as expected by internal setup.

        Each list item will be a dict mapping source name to a DependencyConfig instance.
        """
        driver = [self._normalize_item(i, top_level_url=self.appium_url, top_level_capabilities=self.appium_config) for i in (self.driver_sources or [])]
        elements = [self._normalize_item(i) for i in (self.elements_sources or [])]
        text = [self._normalize_item(i) for i in (self.text_detection or [])]
        image = [self._normalize_item(i) for i in (self.image_detection or [])]
        return {
            KEY_DRIVER_SOURCES: driver,
            KEY_ELEMENTS_SOURCES: elements,
            KEY_TEXT_DETECTION: text,
            KEY_IMAGE_DETECTION: image,
        }

    def device_entries(self) -> Dict[str, Dict[str, Any]]:
        """The ``devices`` block as ``Config`` takes it; each source passes the checks of a top-level source."""
        entries = {identifier: device.model_dump(exclude_none=True) for identifier, device in self.devices.items()}
        for entry in entries.values():
            entry.update({kind: [self._normalize_item(item) for item in entry[kind]] for kind in SOURCE_KINDS if kind in entry})
        return entries


def _parse_api_data_to_model(api_data: Dict[str, Any]) -> ApiData:
    """
    Parse api_data (inline API definition dict) into ApiData. Used at session
    creation and for the add-session-api endpoint. Does not accept file paths;
    callers must pass the parsed API definition to avoid path traversal from
    user-controlled input.
    """
    if not isinstance(api_data, dict):
        raise ValueError("api_data must be a dictionary (inline API definition)")
    content = api_data.get(KEY_API, api_data)
    try:
        return ApiData(**content)
    except ValidationError as e:
        raise ValueError(str(e)) from e


def _get_keyword_parameters(sig: inspect.Signature) -> List[KeywordParameter]:
    """Extract parameter info from a method signature."""
    params = []
    for pname, param in sig.parameters.items():
        if pname == "self":
            continue
        param_type = (
            str(param.annotation)
            if param.annotation != inspect.Parameter.empty
            else "Any"
        )
        default = (
            param.default
            if param.default != inspect.Parameter.empty
            else None
        )
        params.append(
            KeywordParameter(
                name=pname, type=param_type, default=default,
                required=param.default is inspect.Parameter.empty and param.kind is not param.VAR_POSITIONAL,
                variadic=param.kind is param.VAR_POSITIONAL,
            )
        )
    return params

def _extract_keywords_from_class(cls) -> List[KeywordInfo]:
    """Extract keyword info from a class."""
    keywords = []
    for meth_name, meth in inspect.getmembers(cls, predicate=inspect.isfunction):
        if meth_name.startswith(("_", "test")):
            continue
        sig = inspect.signature(meth)
        params = _get_keyword_parameters(sig)
        doc = inspect.getdoc(meth) or ""
        keywords.append(
            KeywordInfo(
                keyword=_humanize_keyword(meth_name),
                keyword_slug=meth_name,
                description=doc,
                parameters=params,
                returns=sig.return_annotation not in (None, type(None), "None"),
                deprecated=".. deprecated::" in doc,
            )
        )
    return keywords

def discover_keywords() -> List[KeywordInfo]:
    """Every keyword a session runs, read from the classes ``build_keywords`` registers."""
    return [info for cls in KEYWORD_SOURCES for info in _extract_keywords_from_class(cls)]

@app.get("/", response_model=HealthCheckResponse, status_code=status.HTTP_200_OK)
@app.get("/health", response_model=HealthCheckResponse, status_code=status.HTTP_200_OK)
async def health_check():
    """
    Health check endpoint for Optics Framework API.
    Returns API status and version.
    """
    return HealthCheckResponse(status=HEALTH_STATUS_RUNNING, version=VERSION)

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on"})
ENV_AI_SELF_HEAL = "OPTICS_AI_SELF_HEAL"
ENV_LLM_PROVIDER = "OPTICS_LLM_PROVIDER"
ENV_LLM_MODEL = "OPTICS_LLM_MODEL"
ENV_CLIENT_IDLE_S = "OPTICS_SERVE_CLIENT_IDLE_S"
DEFAULT_CLIENT_IDLE_S = 900.0
DEFAULT_LLM_PROVIDER = "gemini"
_SELF_HEAL_ENGINE_HINT = (
    "Check the provider and model settings, install its optional dependency, "
    "and configure its credentials."
)


def _env_self_heal_defaults() -> Tuple[bool, Optional[str], Optional[str]]:
    """Service-level self-heal defaults read from the process environment.

    The operator of a running `optics serve`/`optics mcp` process sets these once at
    start-up so an already-integrated platform (its own session creation, driver
    credentials, keyword calls) gets self-heal with no per-request changes. They are
    only defaults, though — a session can override any of them (see
    _resolve_self_heal_settings). Returns (enabled, provider, model) with unset
    provider/model as None so the resolver can layer per-session values on top.
    """
    enabled = os.getenv(ENV_AI_SELF_HEAL, "").strip().lower() in _TRUE_STRINGS
    provider = os.getenv(ENV_LLM_PROVIDER, "").strip() or None
    model = os.getenv(ENV_LLM_MODEL, "").strip() or None
    return enabled, provider, model


def _resolve_self_heal_settings(config: SessionConfig) -> Tuple[bool, List[Dict[str, DependencyConfig]]]:
    """Resolve a session's effective self-heal enablement and llm_models config.

    Precedence, per field: explicit per-session request value > service-level env-var
    default > built-in default. A single serve/mcp process is multi-tenant, so a
    caller can enable/disable self-heal and choose its own LLM provider/model per
    session rather than being locked to the operator's choice. LLM credentials never
    flow through here — each engine reads its own credentials and endpoint from the
    process environment — so exposing provider/model per session adds no credential surface.
    """
    env_enabled, env_provider, env_model = _env_self_heal_defaults()
    enabled = config.ai_self_heal if config.ai_self_heal is not None else env_enabled
    if not enabled:
        return False, []
    provider = config.llm_provider or env_provider or DEFAULT_LLM_PROVIDER
    model = config.llm_model or env_model
    capabilities = {"model": model} if model else {}
    llm_models = [{provider: DependencyConfig(enabled=True, capabilities=capabilities)}]
    return True, llm_models


def _warn_on_start(config: SessionConfig) -> None:
    if getattr(session_manager, "sessions", None):
        internal_logger.warning("Session creation attempted while another session is active.")
    if config.appium_url is not None or config.appium_config is not None:
        msg = (
            "SessionConfig.appium_url and SessionConfig.appium_config are deprecated and will be removed in a future "
            "release. Please provide Appium configuration via a driver_sources entry (e.g. {'appium': {'url': '...', 'capabilities': {...}}})."
        )
        internal_logger.warning(msg)
        warnings.warn(msg, DeprecationWarning, stacklevel=3)


def _session_apis(config: SessionConfig) -> Optional[ApiData]:
    if config.api_data is None:
        return None
    try:
        return _parse_api_data_to_model(config.api_data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"{MSG_INVALID_API_DATA} {e}") from e


ENV_MAX_SESSIONS = "OPTICS_MAX_SESSIONS_PER_CALLER"
# The caller that started each session over HTTP, and the starts in flight per caller. A caller is None unless
# OPTICS_API_TOKENS names callers, so without named callers every request owns every session, as before.
_session_owners: Dict[str, Optional[str]] = {}
_starting: Dict[Optional[str], int] = {}
_owners_lock = threading.Lock()
# Owners and the limit apply to requests to this app only. optics mcp calls the same functions in process, or behind
# the token guard of its own HTTP app, and keeps its own sessions: one MCP client's idle sweep ends another's session.
_REST_REQUEST: ContextVar[bool] = ContextVar("optics_rest_request", default=False)


class _RestRequests:
    """Marks the requests this app serves, for the owners and the limit."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        mark = _REST_REQUEST.set(True)
        try:
            await self.app(scope, receive, send)
        finally:
            _REST_REQUEST.reset(mark)


app.add_middleware(_RestRequests)


def _max_sessions_per_caller() -> Optional[int]:
    """How many sessions each caller may run at once, from ``OPTICS_MAX_SESSIONS_PER_CALLER``; no limit by default."""
    raw = os.environ.get(ENV_MAX_SESSIONS, "").strip()
    if not raw:
        return None
    if not raw.isdigit() or int(raw) < 1:
        raise OpticsError(Code.E0501, f"{ENV_MAX_SESSIONS} must be a whole number from 1 up, not {raw!r}")
    return int(raw)


def _caller_session(session_id: str) -> Optional[Session]:
    """The session, unless another caller started it or the start call of its device: to a caller, that session does not exist."""
    session = session_manager.get_session(session_id)
    if session is None or (_REST_REQUEST.get() and _session_owners.get(session.group.session_id) != current_caller()):
        return None
    return session


def _has_pending_teardown_locked(session_id: str) -> bool:
    return any(not task.done() for task in _teardowns.get(session_id, ())) or any(
        not fut.done() for fut in _deferred_cleanups.get(session_id, ())
    )


def _record_teardown_task(task: asyncio.Task[None], session_id: str, group_id: str) -> None:
    with _owners_lock:
        for sid in (session_id, group_id):
            _teardowns.setdefault(sid, set()).add(task)
            _teardown_groups[sid] = group_id


def _clear_teardown_task_locked(task: asyncio.Task[None], session_id: str, group_id: str) -> None:
    for sid in (session_id, group_id):
        tasks = _teardowns.get(sid)
        if tasks is not None:
            tasks.discard(task)
            if not tasks:
                del _teardowns[sid]
                _teardown_groups.pop(sid, None)


def _record_deferred_cleanup(fut: asyncio.Future[None], session_id: str, group_id: str) -> None:
    with _owners_lock:
        for sid in (session_id, group_id):
            _deferred_cleanups.setdefault(sid, set()).add(fut)


def _clear_deferred_cleanup_locked(fut: asyncio.Future[None], session_id: str, group_id: str) -> None:
    for sid in (session_id, group_id):
        futs = _deferred_cleanups.get(sid)
        if futs is not None:
            futs.discard(fut)
            if not futs:
                del _deferred_cleanups[sid]


def _finish_deferred_fut(deferred_fut: asyncio.Future[None], session_id: str, started: str) -> None:
    if not deferred_fut.done():
        deferred_fut.set_result(None)
    with _owners_lock:
        _clear_deferred_cleanup_locked(deferred_fut, session_id, started)
        if session_manager.get_session(started) is None and not _has_pending_teardown_locked(started):
            _session_owners.pop(started, None)


def _track_deferred_ownership(session: Session, session_id: str, started: str) -> None:
    if not session.has_pending_cleanup():
        return
    loop = asyncio.get_running_loop()
    deferred_fut: asyncio.Future[None] = loop.create_future()
    _record_deferred_cleanup(deferred_fut, session_id, started)

    def _on_done() -> None:
        if not loop.is_closed():
            loop.call_soon_threadsafe(_finish_deferred_fut, deferred_fut, session_id, started)
        else:
            with _owners_lock:
                _clear_deferred_cleanup_locked(deferred_fut, session_id, started)
                if session_manager.get_session(started) is None and not _has_pending_teardown_locked(started):
                    _session_owners.pop(started, None)

    session.register_cleanup_callback(_on_done)


def _pending_teardown_tasks() -> list[asyncio.Future[Any]]:
    with _owners_lock:
        tasks: dict[int, asyncio.Future[Any]] = {}
        for group_tasks in (*_teardowns.values(), *_deferred_cleanups.values()):
            for task in group_tasks:
                if not task.done():
                    tasks[id(task)] = task
        return list(tasks.values())


def _get_caller_pending_teardown(session_id: str) -> Optional[asyncio.Task[None]]:
    with _owners_lock:
        tasks = _teardowns.get(session_id)
        if not tasks:
            return None
        group_id = _teardown_groups.get(session_id, session_id)
        if _REST_REQUEST.get() and _session_owners.get(group_id) != current_caller():
            return None
        return next((task for task in tasks if not task.done()), None)


def _reserve_session(caller: Optional[str]) -> Optional[str]:
    """Count a session the caller is starting; when the caller already runs its limit, count nothing and say why."""
    if not _REST_REQUEST.get():
        return None
    limit = _max_sessions_per_caller()
    with _owners_lock:
        for ended in [
            sid
            for sid in _session_owners
            if session_manager.get_session(sid) is None and not _has_pending_teardown_locked(sid)
        ]:
            del _session_owners[ended]
        running = sum(1 for owner in _session_owners.values() if owner == caller) + _starting.get(caller, 0)
        if limit is not None and running >= limit:
            who = f"Caller '{caller}'" if caller else "This server"
            return (f"{who} already runs {running} of the {limit} sessions {ENV_MAX_SESSIONS} allows; "
                    "stop one with DELETE /v1/sessions/{session_id}/stop first")
        _starting[caller] = _starting.get(caller, 0) + 1
    return None


def _settle_session(caller: Optional[str], session_id: Optional[str]) -> None:
    """Turn the caller's reservation into the session it started, or drop it when the start failed."""
    if not _REST_REQUEST.get():
        return
    with _owners_lock:
        _starting[caller] -= 1
        if session_id:
            _session_owners[session_id] = caller


async def _abandon_start(creating: asyncio.Future, caller: Optional[str]) -> None:
    """End the session a start opens after its request is gone, then give the caller's place back."""
    try:
        late = (await asyncio.gather(creating, return_exceptions=True))[0]
        if isinstance(late, str):
            await _run_lifecycle(session_manager.terminate_session, late)
    finally:
        _settle_session(caller, None)


async def _end_after(launch: Optional[asyncio.Future], session_id: str) -> None:
    """End the session when its launch is over: a launch that a cancelled request left running opens the driver late."""
    session = session_manager.get_session(session_id)
    if session is not None:
        session.begin_closing(whole_group=True)
    deadline = time.monotonic() + _settle_timeout_s()
    launch_timed_out = False
    if launch:
        _, pending = await asyncio.wait(
            {launch},
            timeout=max(0.0, deadline - time.monotonic()),
        )
        launch_timed_out = bool(pending)
    settled = True
    started = session.group.session_id if session is not None else session_id
    if session is not None:
        settled = await session.await_inflight(max(0.0, deadline - time.monotonic()), include_group=True)
        if session.is_connect_pending() or (launch_timed_out and not settled and not session.devices):
            session.taint(whole_group=True)
    await _run_lifecycle(session_manager.terminate_session, session_id)
    if session is not None:
        _track_deferred_ownership(session, session_id, started)
    with _owners_lock:
        if session_manager.get_session(started) is None and not _has_pending_teardown_locked(started):
            _session_owners.pop(started, None)


async def _prepare_self_heal(session_id: str) -> None:
    """Start the LLM engine of the session, or of each device of its devices block; one that cannot start refuses the session."""
    session = session_manager.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    for part in [*session.devices.values()] or [session]:
        await asyncio.to_thread(_prepare_self_heal_engine, part)


async def _launched(session_id: str) -> Optional[str]:
    """Open the app of the session; returns the ID of its driver session."""
    launched = await execute_keyword(session_id, ExecuteRequest(mode=MODE_KEYWORD, keyword=KEYWORD_LAUNCH_APP, params=[]))
    return (launched.data or {}).get(KEY_RESULT)


async def _open(session_id: str, devices: bool) -> SessionResponse:
    """Open what the new session drives: its app, or each device of its devices block and the app of each."""
    if not devices:
        return SessionResponse(session_id=session_id, driver_id=await _launched(session_id))
    session = cast(Session, session_manager.get_session(session_id))
    devices_to_track = tuple(session.devices.values())
    session.set_connect_pending(True)
    try:
        await session.run_locked(
            session.keyword_lock,
            lambda _abort: session.run_on_driver_thread(session.connect),
            also_track=devices_to_track,
        )
    finally:
        session.set_connect_pending(False)
    return SessionResponse(session_id=session_id, devices={
        identifier: StartedDevice(session_id=device.session_id, driver_id=await _launched(device.session_id))
        for identifier, device in session.devices.items()
    })


def _prepare_self_heal_engine(session: Session) -> None:
    try:
        llm = session.optics.get_llm()
    except OpticsError as e:
        raise OpticsError(
            Code.E0603,
            message=mask_secrets(e.message),
            hint=_SELF_HEAL_ENGINE_HINT,
        ) from None
    except Exception as e:
        reason = mask_secrets(plain(e))
        raise OpticsError(
            Code.E0603,
            message=f"AI self-heal is enabled, but its LLM engine could not start: {reason}",
            hint=_SELF_HEAL_ENGINE_HINT,
        ) from None

    if llm is None or not llm.instances:
        raise OpticsError(
            Code.E0603,
            message="AI self-heal is enabled, but no usable LLM engine is configured.",
            hint=_SELF_HEAL_ENGINE_HINT,
        )


@app.post(
    "/v1/sessions/start",
    response_model=SessionResponse,
    responses={
        400: {"description": "Invalid API data in session config"},
        404: {"description": "Session ended before the app launched"},
        409: {"description": _SESSION_CONFLICT_DETAIL},
        429: {"description": "The caller already runs the sessions OPTICS_MAX_SESSIONS_PER_CALLER allows"},
        500: {"description": "Session creation or app launch failed"},
        503: {"description": "The server is draining or holds its session limit; retry after Retry-After"},
    },
)
async def create_session(config: SessionConfig):
    """
    Create a new Optics session with the provided configuration.
    Returns the session ID if successful.

    With a ``devices`` block, one session starts for each device. The reply's ``devices`` maps each
    device to its session ID: send a step to that ID. The sessions share one store of ``${name}``
    values, and modules, popup rules, APIs and templates sent to one of them reach all. Stopping the
    ID of one device ends that device; the ID of the reply itself, or the last device, ends the rest.

    A device that waits for its turn is kept open. When no request comes for a session of the start
    call for ``OPTICS_SERVE_CLIENT_IDLE_S`` seconds (default 900, ``0`` for no limit), that stops until
    the next request, so the device's server can end a session that its client left.
    """
    return await start_session(config, env_number(ENV_CLIENT_IDLE_S, DEFAULT_CLIENT_IDLE_S))


async def start_session(config: SessionConfig, client_idle_s: float = 0) -> SessionResponse:
    """Start the session of ``config``; with ``client_idle_s``, its waiting devices are not kept open once no call came for that long."""
    server_state.refuse_new_session()
    try:
        _warn_on_start(config)
        # Normalize incoming session config (supports deprecated string lists and new dict format)
        normalized = await asyncio.to_thread(config.normalize_sources)
        driver_sources = normalized.get(KEY_DRIVER_SOURCES, [])
        elements_sources = normalized.get(KEY_ELEMENTS_SOURCES, [])
        text_detection = normalized.get(KEY_TEXT_DETECTION, [])
        image_detection = normalized.get(KEY_IMAGE_DETECTION, [])
        ai_self_heal, llm_models = _resolve_self_heal_settings(config)

        if config.project_path and not server_reads_allowed:
            raise OpticsError(Code.E0501, "project_path names a server folder; upload templates with POST /v1/sessions/{session_id}/templates instead")
        devices = await asyncio.to_thread(config.device_entries)
        session_config = config_from({
            "remote_caller": not server_reads_allowed,
            "driver_sources": driver_sources,
            "elements_sources": elements_sources,
            "text_detection": text_detection,
            "image_detection": image_detection,
            "llm_models": llm_models,
            "ai_self_heal": ai_self_heal,
            "project_path": config.project_path,
            "log_level": LOG_LEVEL_DEBUG,
            "save_captures": False,  # do not save screenshots or pagesource when using `optics serve`
            "strict_element_match": bool(config.strict_element_match),
            "ocr_while_waiting": config.ocr_while_waiting is not False,
            "popup_rules": parse_popup_rules(config.popup_rules),
            "permissions": config.permissions,
            "devices": devices,
        })
        templates = (
            discover_templates(config.project_path) if config.project_path else None
        )
        apis = _session_apis(config)
        modules, elements = _read_session_modules(config.modules_csv, config.elements_csv)
        caller = current_caller()
        try:
            refused = _reserve_session(caller)
        except OpticsError as e:
            internal_logger.error("Refusing a session start: %s", e)
            raise HTTPException(status_code=500, detail="The server's session limit is misconfigured") from e
        if refused:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=refused)
        creating = asyncio.ensure_future(asyncio.to_thread(
            session_manager.create_session,
            session_config,
            test_cases=None,
            modules=modules,
            elements=elements,
            apis=apis,
            templates=templates,
            devices=list(devices),
            left_after_s=client_idle_s,
        ))
        try:
            session_id = await asyncio.shield(creating)
        except BaseException:
            # A cancelled request leaves the thread opening the session, so its place stays taken until that ends.
            await asyncio.shield(_spawn_stop(_abandon_start(creating, caller)))
            raise
        # Owned before the launch below, which runs as this caller.
        _settle_session(caller, session_id)
        launch: Optional[asyncio.Future] = None
        try:
            reconfigure_logging(session_config)
            of_devices = {
                f"{identifier}.{kind}": sources
                for identifier, entry in devices.items() for kind, sources in entry.items() if kind in SOURCE_KINDS
            }
            internal_logger.info(
                "Created session %s with sources: %s",
                session_id,
                _loggable({**normalized, **of_devices})
            )
            if session_config.ai_self_heal:
                await _prepare_self_heal(session_id)
            launch = asyncio.ensure_future(_open(session_id, bool(devices)))
            _launches.add(launch)
            launch.add_done_callback(_on_launch_done)
            return await asyncio.shield(launch)
        except BaseException:
            # The caller never gets this id, so nothing else can end the session.
            await asyncio.shield(_spawn_stop(_end_after(launch, session_id)))
            raise
    except HTTPException:
        raise
    except SessionLimitReached as e:
        raise session_limit_reached(e.limit) from e
    except OpticsError as e:
        internal_logger.error(f"Failed to create session: {e}")
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    except Exception as e:
        internal_logger.error(f"Failed to create session: {e}")
        raise HTTPException(status_code=500, detail=f"{MSG_SESSION_CREATION_FAILED} {plain(e)}") from e


def _normalize_param_value(name: str, val: str | List[str], is_list_param: bool = False) -> List[str]:
    """
    Normalize a parameter value to a list of strings.
    Similar to _normalize_fallback_values in optics.py.

    Args:
        name: Parameter name for error messages
        val: Parameter value (str or List[str])
        is_list_param: Whether this parameter is expected to be a list type

    Returns:
        List[str]: Normalized list of strings. If is_list_param is True and val is a list,
                   returns a list containing a JSON-serialized version of the list.

    Raises:
        ValueError: If list is empty
        TypeError: If value is not str or List[str]
    """
    if val is None:
        return []
    if isinstance(val, list):
        if not val:
            raise ValueError(f"Empty list not allowed for parameter '{name}'")
        if not all(isinstance(x, str) for x in val):
            raise TypeError(f"Parameter '{name}' must be List[str], got mixed types")

        # If this is a list parameter, serialize it as JSON so it's treated as a single value
        if is_list_param:
            return [json.dumps(val)]
        return val
    if isinstance(val, str):
        return [val]
    raise TypeError(f"Parameter '{name}' must be str or List[str], got {type(val)}")


class _NamedParamsContext(NamedTuple):
    """Holds normalized named-param state for fallback execution."""

    normalized_param_lists: List[List[str]]
    provided_param_names: List[str]
    all_param_names: List[str]
    param_defaults: Dict[str, Any]


def _keyword_execution_params(session_id: str, keyword: str, param_list: List[Any]) -> ExecutionParams:
    """Build ExecutionParams for a single keyword run."""
    return ExecutionParams(
        session_id=session_id,
        mode=MODE_KEYWORD,
        keyword=keyword,
        params=param_list,
        runner_type=RUNNER_TYPE_KEYWORD,
        output=OutputMode.NONE,
    )


def _decode_template_base64(value: str) -> bytes:
    """Decode base64 image bytes; supports raw base64 or data URL (data:...;base64,...)."""
    s = value.strip()
    if s.startswith(DATA_URL_PREFIX):
        idx = s.find(BASE64_SEPARATOR)
        if idx != -1:
            s = s[idx + len(BASE64_SEPARATOR):]
    data = base64.b64decode(s)
    image_size(data)
    return data


def _write_bytes_to_path(path: str, data: bytes) -> None:
    """Write bytes to a file (sync). Use via asyncio.to_thread in async code."""
    with open(path, "wb") as f:
        f.write(data)


def _safe_template_filename(name: str) -> str:
    """
    Return a safe filename stem for a template from its logical name.
    Keeps the name's safe chars [a-zA-Z0-9_.-] for readability and adds a short hash of the
    whole name, so two names that sanitize alike ("Pay Now!", "Pay Now?") never share a file.
    Raises ValueError for path-like or otherwise invalid names (we do not allow them).
    """
    if "/" in name or "\\" in name or ".." in name:
        raise ValueError("Template name must not contain path segments (/, \\, ..)")
    stem = re.sub(r"[^a-zA-Z0-9_.-]", "_", name).strip("._")
    if not stem or stem in (".", ".."):
        raise ValueError("Template name is invalid or reserved")
    if len(stem) > 200:
        raise ValueError("Template name is too long")
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    return f"{stem}-{digest}"


def _build_named_param_context(
    method: Callable[..., Any], params: Dict[str, str | List[str]]
) -> _NamedParamsContext:
    """Normalize named params and build context for fallback combos."""
    sig = inspect.signature(method)
    all_param_names = [
        p.name
        for p in sig.parameters.values()
        if p.name != "self" and p.kind != inspect.Parameter.KEYWORD_ONLY
    ]
    normalized_param_lists: List[List[str]] = []
    provided_param_names: List[str] = []
    param_defaults: Dict[str, Any] = {}
    for param_name in all_param_names:
        param = sig.parameters[param_name]
        is_list_param = _is_list_type(param.annotation)
        if param_name in params:
            normalized_param_lists.append(
                _normalize_param_value(param_name, params[param_name], is_list_param)
            )
            provided_param_names.append(param_name)
        elif param.default != inspect.Parameter.empty:
            param_defaults[param_name] = param.default
        else:
            raise ValueError(f"Required parameter '{param_name}' not provided in named params")
    return _NamedParamsContext(
        normalized_param_lists=normalized_param_lists,
        provided_param_names=provided_param_names,
        all_param_names=all_param_names,
        param_defaults=param_defaults,
    )


def _build_positional_normalized(
    params: List[str | List[str]]
) -> List[List[str]]:
    """Normalize positional params to list-of-lists for fallback combos."""
    return [_normalize_param_value(f"param_{i}", p) for i, p in enumerate(params)]


def _combo_to_positional_named(
    combo: tuple,
    ctx: _NamedParamsContext,
) -> List[Any]:
    """One named-param combo as positional args in method order; a param the caller left out keeps the keyword's own default."""
    values = {**ctx.param_defaults, **dict(zip(ctx.provided_param_names, combo))}
    return [values[name] for name in ctx.all_param_names]


async def _try_combos_named(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    ctx: _NamedParamsContext,
    cancelled: Callable[[], bool] | None = None,
) -> Any:
    """Try the named-param combos in order; return the first success."""
    element_pool = dict(zip(ctx.provided_param_names, ctx.normalized_param_lists)).get("element", ())

    async def attempt(combo: tuple) -> Any:
        if len(element_pool) > 1:
            fallback.bind_alternatives("element", element_pool)
        args = _combo_to_positional_named(combo, ctx)
        return await engine.execute(_keyword_execution_params(session_id, keyword, args))

    return await fallback.run_async(ctx.normalized_param_lists, attempt, f"keyword '{keyword}'", cancelled=cancelled)


async def _try_combos_positional(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    normalized_param_lists: List[List[str]],
    method: Callable[..., Any] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Any:
    """Try the positional combos in order; return the first success."""
    first_param = (
        next((p.name for p in inspect.signature(method).parameters.values() if p.name != "self"), None)
        if method
        else None
    )
    first_pool = next(iter(normalized_param_lists), ())
    element_pool = first_pool if first_param == "element" and len(first_pool) > 1 else ()

    async def attempt(combo: tuple) -> Any:
        if element_pool:
            fallback.bind_alternatives("element", element_pool)
        return await engine.execute(_keyword_execution_params(session_id, keyword, list(combo)))

    return await fallback.run_async(normalized_param_lists, attempt, f"keyword '{keyword}'", cancelled=cancelled)


def _reject_server_env_read(keyword_slug: str, params: Any) -> None:
    """Refuse ``Read Data`` ``ENV:NAME``: the server has no caller authentication, so
    honouring it would return any server environment variable to whoever asks."""
    if keyword_slug != "read_data":
        return
    if isinstance(params, dict):
        file_path = params.get("file_path")
    else:
        file_path = params[1] if len(params) > 1 else None
    candidates = file_path if isinstance(file_path, list) else [file_path]
    if any(reads_environment(item) for item in candidates):
        raise OpticsError(Code.E0501, "Read Data ENV: is only available to project runs, not API callers")


_Params = List[str | List[str]] | Dict[str, str | List[str]]


def _raw_places(method: Callable[..., Any]) -> set[int | str]:
    """The params a keyword reads as written: their positions, and their names for a params map."""
    raw = utils.raw_param_indices(method)
    return raw | {utils.STORE_AS} | {name for place, name in enumerate(inspect.signature(method).parameters) if place in raw}


def _split_request_store_as(params: _Params) -> tuple[_Params, str | None]:
    """Split ``store_as`` off list or dict request params, validating its name when given."""
    if isinstance(params, dict):
        if utils.STORE_AS not in params:
            return params, None
        rest = {name: value for name, value in params.items() if name != utils.STORE_AS}
        written = params[utils.STORE_AS]
        if not isinstance(written, str):
            raise OpticsError(Code.E0403, message="store_as needs a name, e.g. store_as=balance.")
        return rest, utils.store_name(written)
    clean, store_as = utils.split_store_as(params)
    if store_as is not None:
        utils.require_store_name(store_as)
    return clean, store_as


def _held(elements: ElementData, value: str | List[str]) -> str | List[str]:
    found = utils.with_known_values(elements, value if isinstance(value, list) else [value])
    return found if isinstance(value, list) or len(found) != 1 else found[0]


def _with_held_values(session: Session, method: Callable[..., Any], params: _Params) -> _Params:
    """``params`` with each ``${name}`` the session holds replaced; any other ``${...}`` stays, as do the params of a keyword that reads ``${name}`` itself."""
    elements = session.elements
    if getattr(method, "_substitutes_own_vars", False):
        return params
    raw = _raw_places(method)
    if isinstance(params, dict):
        return {name: value if name in raw else _held(elements, value) for name, value in params.items()}
    return [value if place in raw else _held(elements, value) for place, value in enumerate(params)]


def _sharing(session: Session) -> List[Session]:
    """The sessions that share modules, rules, APIs and templates with ``session``: those of its start call."""
    return [session.group, *session.group.devices.values()]


def _one_device(session: Session) -> None:
    """Refuse the ID a start call with a devices block gives the call itself: a step runs on one device."""
    if session.devices:
        raise OpticsError(Code.E0501, message=(
            f"Session {session.session_id} has devices {', '.join(session.devices)}: "
            "send this to the session of one of them, as the start call listed them."))


def _refuse_devices_call(session: Session) -> None:
    """``_one_device`` for an endpoint that maps no error itself."""
    try:
        _one_device(session)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e


async def _execute_keyword_with_fallback(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    params: _Params,
    method: Callable[..., Any],
    cancelled: Callable[[], bool] | None = None,
) -> Any:
    """Execute a keyword via ExecutionEngine, trying its params' fallback values as the CSV runner does."""
    if isinstance(params, dict):
        ctx = _build_named_param_context(method, params)
        if ctx.normalized_param_lists:
            return await _try_combos_named(engine, session_id, keyword, ctx, cancelled=cancelled)
        params = []
    fallback.check_arity(method, len(params), keyword)
    return await _try_combos_positional(
        engine,
        session_id,
        keyword,
        _build_positional_normalized(params),
        method,
        cancelled=cancelled,
    )


async def _setup_request_template_overrides(
    session: Session, template_images: Optional[Dict[str, str]]
) -> List[str]:
    """Write template images to a temp dir and update session.request_template_overrides. Returns temp dirs for cleanup."""
    if not template_images:
        return []
    temp_dir = tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX)
    for name, b64_value in template_images.items():
        try:
            safe_stem = _safe_template_filename(name)
        except ValueError as e:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail=str(e)) from e  # NOSONAR delete_session turns this into a 500
        try:
            raw = _decode_template_base64(b64_value)
        except (ValueError, OpticsError) as e:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail=f"{MSG_INVALID_BASE64_IMAGE} {e}") from e  # NOSONAR delete_session turns this into a 500
        path = os.path.join(temp_dir, f"{safe_stem}{TEMPLATE_EXT_PNG}")
        await asyncio.to_thread(_write_bytes_to_path, path, raw)
        session.request_template_overrides[name] = path
    return [temp_dir]


def _emit_execution_event(
    session: Session,
    execution_id: str,
    status_value: str,
    message: str,
) -> None:
    session.event_queue.put_nowait(
        ExecutionEvent(
            execution_id=execution_id,
            status=status_value,
            message=message,
        ).model_dump()
    )


def _cleanup_request_temp_overrides(session: Session, request_temp_dirs: List[str]) -> None:
    session.request_template_overrides.clear()
    for dir_path in request_temp_dirs:
        try:
            shutil.rmtree(dir_path, ignore_errors=True)
        except OSError as e:
            internal_logger.warning(
                "Failed to remove request template directory %s: %s", dir_path, e
            )


def _conflict_http_error(e: SessionConflictError) -> HTTPException:
    return HTTPException(status_code=409, detail=str(e) or _SESSION_CONFLICT_DETAIL)


def _execution_http_exception(e: Exception) -> HTTPException:
    if isinstance(e, HTTPException):
        return e
    if isinstance(e, OpticsError):
        return HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True))
    return HTTPException(status_code=500, detail=f"{MSG_EXECUTION_FAILED} {plain(e)}")


async def _run_keyword_locked(
    session: Session,
    session_id: str,
    request: ExecuteRequest,
    execution_id: str,
    terminal_emitted: List[bool],
    cancel_flag: threading.Event,
) -> Any:
    """Run one keyword inside a shielded task owning ``session.request_lock``."""
    if cancel_flag.is_set() or terminal_emitted[0]:
        raise asyncio.CancelledError
    _emit_execution_event(session, execution_id, STATUS_RUNNING, f"Starting keyword: {request.keyword}")
    request_temp_dirs: List[str] = []
    try:
        request_temp_dirs = await _setup_request_template_overrides(session, request.template_images)
        _one_device(session)
        keywords = build_keywords(session)
        keywords.action_keyword._start_popup_run()

        keyword_slug = "_".join(request.keyword.split()).lower()
        method = keywords.keyword_map.get(keyword_slug)
        if not method:
            raise keyword_not_found(request.keyword, keywords.keyword_map)

        params, store_as = _split_request_store_as(request.params)
        params = _with_held_values(session, method, params)
        _reject_server_env_read(keyword_slug, params)

        engine = ExecutionEngine(session_manager)
        with observe_keyword(keyword_slug, cancelled=cancel_flag.is_set), holding_logs_for_secret(store_as):
            result = await _execute_keyword_with_fallback(
                engine,
                session_id,
                request.keyword,
                params,
                method,
                cancelled=cancel_flag.is_set,
            )
            if store_as is not None and not cancel_flag.is_set() and not terminal_emitted[0]:
                utils.store_result(session.elements, store_as, result)

        if not terminal_emitted[0]:
            terminal_emitted[0] = True
            _emit_execution_event(
                session,
                execution_id,
                STATUS_SUCCESS,
                f"Keyword {request.keyword} executed successfully",
            )
        return result
    except Exception as e:
        if not terminal_emitted[0]:
            terminal_emitted[0] = True
            _emit_execution_event(session, execution_id, STATUS_FAIL, f"{request.keyword}: {plain(e)}")
        raise
    finally:
        _cleanup_request_temp_overrides(session, request_temp_dirs)


async def _run_keyword_request(
    session_id: str,
    request: ExecuteRequest,
    *,
    allow_when_closing: bool = False,
) -> ExecutionResponse:
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    if request.mode != MODE_KEYWORD or not request.keyword:
        raise HTTPException(status_code=400, detail=MSG_ONLY_KEYWORD_MODE_SUPPORTED)  # NOSONAR delete_session turns this into a 500
    if isinstance(session.elements, ElementData):
        use_secrets(session.elements.secrets)

    execution_id = str(uuid.uuid4())
    terminal_emitted = [False]

    def on_cancel() -> None:
        if not terminal_emitted[0]:
            terminal_emitted[0] = True
            _emit_execution_event(
                session,
                execution_id,
                STATUS_CANCELLED,
                f"Keyword {request.keyword} cancelled by client disconnect",
            )

    try:
        result = await session.run_locked(
            session.request_lock,
            lambda cancel_flag: _run_keyword_locked(
                session, session_id, request, execution_id, terminal_emitted, cancel_flag
            ),
            allow_when_closing=allow_when_closing,
            on_cancel=on_cancel,
        )
    except SessionConflictError as e:
        raise _conflict_http_error(e) from e
    except Exception as e:
        raise _execution_http_exception(e) from e

    return ExecutionResponse(
        execution_id=execution_id,
        status=STATUS_SUCCESS,
        data={KEY_RESULT: result} if not isinstance(result, dict) else result,
    )


@app.post(
    "/v1/sessions/{session_id}/action",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": _SESSION_CONFLICT_DETAIL},
        500: {"description": MSG_KEYWORD_FAILED},
    },
)
async def execute_keyword(session_id: str, request: ExecuteRequest):
    """
    Execute a keyword in the specified session.
    Supports both positional and named parameters with fallback support.
    A ``${name}`` the session holds is replaced by its value; any other ``${...}`` is sent as written.
    Optional template_images: names to base64 image data for vision-based keywords.
    Returns execution status and result.
    """
    return await _run_keyword_request(session_id, request)


@app.post(
    "/v1/sessions/{session_id}/templates",
    responses={
        400: {"description": "Invalid base64 image data or unsafe template name"},
        404: {"description": SESSION_NOT_FOUND},
    },
)
async def upload_template(session_id: str, body: TemplateUploadRequest):
    """
    Upload a template image for the session. The name can be used in execute
    params (e.g. element) for vision-based keywords. Overwrites if name exists.
    """
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    try:
        raw = _decode_template_base64(body.image_base64)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{MSG_INVALID_BASE64_IMAGE} {e}") from e
    # The folder of the start call: it stays until the last of its devices ends.
    base_dir = session.group._session_dir
    os.makedirs(base_dir, exist_ok=True)
    try:
        safe_stem = _safe_template_filename(body.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    path = os.path.join(base_dir, f"{safe_stem}{TEMPLATE_EXT_PNG}")
    await asyncio.to_thread(_write_bytes_to_path, path, raw)
    for sharing in _sharing(session):
        sharing.inline_templates[body.name] = path
    return {"name": body.name, "status": STATUS_OK}


_REQUIRED_COLUMNS = {"modules_csv": ("module_name", "module_step"), "elements_csv": ("element_name",)}


def _request_rows(text: str, field: str) -> list:
    """A request CSV's rows; a row a project file would skip is refused instead of silently dropping what it held."""
    text = text.lstrip("\ufeff")
    required = _REQUIRED_COLUMNS[field]
    headers = {h.strip().lower() for h in next(csv.reader(io.StringIO(text)), [])}
    if text.strip() and not headers.issuperset(required):
        raise OpticsError(Code.E0501, message=f"{field} needs the columns {', '.join(required)}")
    rows = csv_rows(io.StringIO(text))
    for n, row in enumerate(rows, 1):
        filled = any(str(value).strip() for key, value in row.items() if key is not None)
        if filled and not all(row.get(column, "").strip() for column in required):
            raise OpticsError(Code.E0501, message=f"{field} row {n} needs {' and '.join(required)}")
    return rows


def _read_session_modules(modules_csv: str, elements_csv: str) -> Tuple[Optional[ModuleData], ElementData]:
    """The modules and elements the CSV text holds, parsed as a project's own CSV files are."""
    try:
        modules = modules_from_rows(_request_rows(modules_csv, "modules_csv"))
        elements = elements_from_rows(_request_rows(elements_csv, "elements_csv"))
    except (csv.Error, ValueError, KeyError, TypeError) as e:
        raise OpticsError(Code.E0501, message="The modules or elements CSV could not be read", cause=e) from e
    return (ModuleData(modules=modules) if modules else None), ElementData(elements=elements)


@app.put(
    "/v1/sessions/{session_id}/modules",
    responses={
        400: {"description": "Modules or elements that cannot be read (E0501)"},
        404: {"description": SESSION_NOT_FOUND},
    },
)
async def replace_session_modules(session_id: str, body: SessionModulesUpdate):
    """
    Replace the modules the session can run, and add the elements they name. A popup rule that runs a module
    reads them on every check, so the next step already uses them. Empty text removes the modules.
    """
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    sharing = _sharing(session)
    try:
        modules, elements = _read_session_modules(body.modules_csv or "", body.elements_csv)
        # Through a device where there is one: it refuses a name that a device's values hold.
        store = sharing[-1].elements
        if isinstance(store, ElementData):
            store.elements.update(elements.elements)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    if body.modules_csv is not None:
        for member in sharing:
            member.modules = modules
    return {"modules": len(modules.modules) if modules else 0, "elements": len(elements.elements)}


@app.put(
    "/v1/sessions/{session_id}/popup_rules",
    responses={
        400: {"description": "A rule list that cannot be read (E0501)"},
        404: {"description": SESSION_NOT_FOUND},
    },
)
async def replace_popup_rules(session_id: str, body: PopupRulesUpdate):
    """
    Replace the session's popup rules. The popup guard reads them on every check,
    so the next step already uses the new list. An empty list turns popup handling off.
    """
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    try:
        rules = parse_popup_rules(body.popup_rules)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    for sharing in _sharing(session):
        sharing.config.popup_rules = rules
    return {"popup_rules": len(rules)}


@app.put(
    "/v1/sessions/{session_id}/appium_settings",
    responses={
        400: {"description": "The session's driver cannot change Appium settings"},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": _SESSION_CONFLICT_DETAIL},
        500: {"description": "The device refused the settings"},
    },
)
async def update_appium_settings(session_id: str, body: AppiumSettingsUpdate):
    """
    Change Appium settings of the running session, for example the iOS
    ``autoClickAlertSelector`` that answers system alerts as they appear.
    """
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    _refuse_devices_call(session)

    def _apply_settings() -> None:
        driver = session.driver.active_instance if session.driver else None
        update = getattr(driver, "update_appium_settings", None)
        if update is None:
            raise HTTPException(
                status_code=400,
                detail="The session's driver cannot change Appium settings.",
            )
        session.on_device(update, body.settings)

    try:
        await session.run_locked(
            session.keyword_lock,
            lambda _cancel_flag: session.run_on_driver_thread(_apply_settings),
        )
    except HTTPException:
        raise
    except SessionConflictError as e:
        raise _conflict_http_error(e) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not change the Appium settings: {e}") from e
    return {"settings": sorted(body.settings)}


@app.post(
    "/v1/sessions/{session_id}/api",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        400: {"description": "Invalid API data format"},
        404: {"description": SESSION_NOT_FOUND},
    },
)
async def add_session_api(session_id: str, body: Annotated[Dict[str, Any], Body(...)]):
    """
    Add or replace API definitions for the session. Request body must be a JSON
    object: either { "api": { "collections": ... } } or the api content at root.
    Replaces session API data (same semantics as Add API keyword).
    """
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    try:
        api_data = _parse_api_data_to_model(body)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"{MSG_INVALID_API_DATA} {e}",
        ) from e
    for sharing in _sharing(session):
        sharing.apis = api_data


# Helper for DRY keyword execution endpoints
async def run_keyword_endpoint(
    session_id: str,
    keyword: str,
    params: Optional[List[str | List[str]] | Dict[str, str | List[str]]] = None
) -> Any:
    """
    Helper to execute a keyword for a session using the execute_keyword endpoint.
    Supports both positional and named parameters with fallback support.
    """
    safe_params: List[str | List[str]] | Dict[str, str | List[str]] = params or []
    request = ExecuteRequest(mode=MODE_KEYWORD, keyword=keyword, params=safe_params)
    return await execute_keyword(session_id, request)


@app.get(
    "/v1/sessions/{session_id}/screenshot",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": _SESSION_CONFLICT_DETAIL},
        500: {"description": MSG_KEYWORD_FAILED},
    },
)
async def capture_screenshot(session_id: str):
    """
    Capture a screenshot in the specified session.
    Returns the screenshot result.
    """
    return await run_keyword_endpoint(session_id, "capture_screenshot")

@app.get(
    "/v1/sessions/{session_id}/driver-id",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": _SESSION_CONFLICT_DETAIL},
        500: {"description": MSG_KEYWORD_FAILED},
    },
)
async def get_driver_session_id(session_id: str):
    """
    Get the underlying Driver session ID for this Optics session.
    Returns ExecutionResponse with the session id in data.result.
    """
    return await run_keyword_endpoint(session_id, "get_driver_session_id")

@app.get(
    "/v1/sessions/{session_id}/variables",
    responses={404: {"description": SESSION_NOT_FOUND}},
)
async def get_session_variables(session_id: str):
    """Return the session's ``${variable}`` namespace: name -> ordered values."""
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    elements = session.elements
    return {"variables": elements.snapshot() if isinstance(elements, ElementData) else {}}

@app.get(
    "/v1/sessions/{session_id}/elements",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": _SESSION_CONFLICT_DETAIL},
        500: {"description": MSG_KEYWORD_FAILED},
    },
)
async def get_elements(
    session_id: str,
    filter_config: Optional[List[str]] = Query(None, description="Filter types: all, interactive, buttons, inputs, images, text"),
    compact: bool = Query(False, description="Return only actionable elements (folded labels) plus read-only text, as a compact token-lean list (Appium and Playwright sources)")
):
    """
    Get interactive elements from the current session screen.

    Args:
        session_id: The session ID
        filter_config: Optional list of filter types. Valid values:
            - "all": Show all elements (default when None or empty)
            - "interactive": Only interactive elements
            - "buttons": Only button elements
            - "inputs": Only input/text field elements
            - "images": Only image elements
            - "text": Only text elements
            Can be combined: ?filter_config=buttons&filter_config=inputs
        compact: When true, ignore filter_config and return the compact list
            ({i, label, cls, bounds, act, rid?, rid_attr?, loc?, offscreen?}) instead of the full element dump.

    Returns:
        The elements result.
    """
    params: Dict[str, str | List[str]] = {}
    if filter_config:
        params[PARAM_FILTER_CONFIG] = filter_config
    if compact:
        params["compact"] = "true"
    return await run_keyword_endpoint(session_id, "get_interactive_elements", params or None)

@app.get(
    "/v1/sessions/{session_id}/source",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": _SESSION_CONFLICT_DETAIL},
        500: {"description": MSG_KEYWORD_FAILED},
    },
)
async def get_pagesource(session_id: str):
    """
    Capture the page source from the current session.
    Returns the page source result.
    """
    return await run_keyword_endpoint(session_id, "capture_pagesource")

@app.get(
    "/v1/sessions/{session_id}/screen_elements",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": _SESSION_CONFLICT_DETAIL},
        500: {"description": MSG_KEYWORD_FAILED},
    },
)
async def screen_elements(session_id: str):
    """
    Capture and get screen elements from the current session.
    Returns the screen elements result.
    """
    return await run_keyword_endpoint(session_id, "get_screen_elements")

@app.get(
    "/v1/sessions/{session_id}/events",
    responses={
        404: {"description": SESSION_NOT_FOUND},
    },
)
async def stream_events(session_id: str):
    """
    Stream execution events for the specified session using Server-Sent Events (SSE).
    """
    session = _caller_session(session_id)
    if not session:
        internal_logger.error(f"Session not found for event streaming: {session_id}")
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    _refuse_devices_call(session)
    internal_logger.info(f"Starting event stream for session {session_id}")
    return EventSourceResponse(event_generator(session))

@app.get("/v1/sessions/{session_id}/workspace/stream", responses={404: {"description": SESSION_NOT_FOUND}})
async def stream_workspace(
    session_id: str,
    interval_ms: int = Query(2000, description="Polling interval in milliseconds (minimum 500ms)"),
    include_source: bool = Query(False, description="Include page source in workspace data"),
    filter_config: Optional[List[str]] = Query(None, description="Filter types for elements: all, interactive, buttons, inputs, images, text")
):
    """
    Stream workspace data (screenshot, elements, optionally source) for the specified session using Server-Sent Events (SSE).
    Only emits updates when workspace data actually changes, reducing load on the driver.
    """
    session = _caller_session(session_id)
    if not session:
        internal_logger.error(f"Session not found for workspace streaming: {session_id}")
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    _refuse_devices_call(session)

    # Enforce minimum interval to prevent tight loops
    interval_seconds = max(0.5, interval_ms / 1000.0)

    internal_logger.info(f"Starting workspace stream for session {session_id}, interval={interval_seconds}s, include_source={include_source}")
    return EventSourceResponse(workspace_generator(session, interval_seconds, include_source, filter_config))

@app.get("/v1/keywords", response_model=List[KeywordInfo])
async def list_keywords():
    """
    List all available keywords and their parameters.
    """
    return discover_keywords()


def _empty_workspace_data(include_source: bool) -> Dict[str, Any]:
    """Return empty workspace data for error fallback."""
    data: Dict[str, Any] = {
        KEY_SCREENSHOT: "",
        KEY_ELEMENTS: [],
        KEY_SCREENSHOT_FAILED: True,
    }
    if include_source:
        data[KEY_SOURCE] = ""
    return data


async def _capture_source_safe(session: Session, verifier: Verifier) -> str:
    """Capture pagesource, returning a masked string or empty string on failure."""
    try:
        source = await session.run_on_driver_thread(session.on_device, verifier.capture_pagesource)
        page_source = source.get("page_source") if isinstance(source, dict) else source
        if not isinstance(page_source, str) or not page_source:
            return ""
        return mask_secrets(page_source)
    except Exception as e:
        internal_logger.warning(f"Failed to capture pagesource: {e}")
        return ""


async def _capture_workspace_locked(
    session: Session,
    verifier: Verifier,
    include_source: bool,
    filter_config: Optional[List[str]],
    cancel_flag: threading.Event,
) -> tuple[Any, Any, str]:
    if cancel_flag.is_set():
        raise asyncio.CancelledError
    screenshot_np = await session.run_on_driver_thread(session.on_device, verifier._safe_capture_screenshot_np)
    if cancel_flag.is_set():
        raise asyncio.CancelledError
    elements = await session.run_on_driver_thread(
        session.on_device, verifier._collect_interactive_elements, filter_config, screenshot_np
    )
    if cancel_flag.is_set():
        raise asyncio.CancelledError
    source = await _capture_source_safe(session, verifier) if include_source else ""
    return screenshot_np, elements, source


async def _gather_workspace_data(
    session: Session,
    include_source: bool = False,
    filter_config: Optional[List[str]] = None
) -> Dict[str, Any]:
    """
    Gather workspace data (screenshot, elements, optionally source) from a session.
    Returns a dict with screenshot, elements, and optionally source.
    """
    try:
        if isinstance(session.elements, ElementData):
            use_secrets(session.elements.secrets)
        verifier = session.optics.build(Verifier)

        # Capture one frame and derive both the returned image and the element bounds
        # from it, so bounds are scaled to the exact screenshot pixel space the client
        # renders (see Verifier._collect_interactive_elements).
        screenshot_np, elements, source = await session.run_locked(
            session.keyword_lock,
            lambda cancel_flag: _capture_workspace_locked(
                session, verifier, include_source, filter_config, cancel_flag
            ),
        )
        screenshot = (
            await asyncio.to_thread(encode_numpy_to_base64, screenshot_np)
            if screenshot_np is not None else ""
        )

        workspace_data: Dict[str, Any] = {
            KEY_SCREENSHOT: screenshot or "",
            KEY_ELEMENTS: elements or [],
            KEY_SCREENSHOT_FAILED: not screenshot,
        }

        if include_source:
            workspace_data[KEY_SOURCE] = source

        return workspace_data
    except Exception as e:
        internal_logger.error(f"Error gathering workspace data: {e}")
        return _empty_workspace_data(include_source)

def _compute_workspace_hash(workspace_data: Dict[str, Any]) -> str:
    """
    Compute a hash of workspace data for change detection.
    Uses screenshot and elements, optionally source if included.
    """
    # Create a canonical representation for hashing
    hash_data = {
        KEY_SCREENSHOT: workspace_data.get(KEY_SCREENSHOT, ""),
        KEY_ELEMENTS: json.dumps(workspace_data.get(KEY_ELEMENTS, []), sort_keys=True),
    }
    if KEY_SOURCE in workspace_data:
        hash_data[KEY_SOURCE] = workspace_data.get(KEY_SOURCE, "")

    hash_str = json.dumps(hash_data, sort_keys=True)
    return hashlib.sha256(hash_str.encode()).hexdigest()

async def workspace_generator(
    session: Session,
    interval_seconds: float,
    include_source: bool = False,
    filter_config: Optional[List[str]] = None
):
    """
    Generator for streaming workspace updates with change detection.
    Only emits when workspace data actually changes.
    """
    HEARTBEAT_INTERVAL = 15.0  # seconds
    last_heartbeat = asyncio.get_event_loop().time()
    # Each subscriber compares with what it was sent, so a second one, or a reconnect, gets the current screen first.
    last_hash: Optional[str] = None

    while True:
        try:
            # Check if session still exists
            if not session_manager.get_session(session.session_id):
                internal_logger.warning(f"Session {session.session_id} no longer exists, ending workspace stream")
                break

            # Gather workspace data
            workspace_data = await _gather_workspace_data(session, include_source, filter_config)

            # Compute hash for change detection
            current_hash = _compute_workspace_hash(workspace_data)

            # Only emit if data changed
            if current_hash != last_hash:
                last_hash = current_hash
                internal_logger.debug(f"Workspace data changed for session {session.session_id}, emitting update")
                yield {KEY_DATA: json.dumps(workspace_data)}
                last_heartbeat = asyncio.get_event_loop().time()
            else:
                # No change, check if we need to send heartbeat
                now = asyncio.get_event_loop().time()
                if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                    internal_logger.debug(f"Heartbeat for workspace stream session {session.session_id}")
                    yield {KEY_DATA: json.dumps({KEY_TYPE: WORKSPACE_TYPE_HEARTBEAT, KEY_TIMESTAMP: now})}
                    last_heartbeat = now

            # Wait for next interval
            await asyncio.sleep(interval_seconds)

        except asyncio.CancelledError:
            internal_logger.warning(f"Workspace stream cancelled for session {session.session_id}")
            raise
        except Exception as e:
            internal_logger.error(f"Error in workspace stream for session {session.session_id}: {e}")
            yield {KEY_DATA: json.dumps({
                KEY_TYPE: WORKSPACE_TYPE_ERROR,
                KEY_MESSAGE: plain(e),
                KEY_SCREENSHOT: "",
                KEY_ELEMENTS: [],
                KEY_SCREENSHOT_FAILED: True
            })}
            # Wait before retrying to avoid tight error loops
            await asyncio.sleep(interval_seconds)

async def _cancel_tasks(*tasks: asyncio.Task[Any]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _next_session_event(
    session: Session,
    closed: asyncio.Event,
    timeout: float,
) -> tuple[bool, Any]:
    """Wait for the next queued event or until ``closed`` fires or ``timeout`` elapses."""
    if not session.event_queue.empty():
        return True, session.event_queue.get_nowait()
    if closed.is_set() or session_manager.get_session(session.session_id) is None:
        return False, None
    get_task = asyncio.create_task(session.event_queue.get())
    closed_task = asyncio.create_task(closed.wait())
    try:
        try:
            async with asyncio.timeout(timeout):
                _, pending = await asyncio.wait(
                    {get_task, closed_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
        except TimeoutError:
            pending = {get_task, closed_task}
        await _cancel_tasks(*pending)
        if get_task.done() and not get_task.cancelled():
            return True, get_task.result()
        return False, None
    except BaseException:
        await _cancel_tasks(get_task, closed_task)
        raise


async def event_generator(session: Session):
    """
    Generator for streaming execution events and heartbeats for a session.
    Yields events as SSE data.
    """
    HEARTBEAT_INTERVAL = 15  # seconds
    loop = asyncio.get_running_loop()
    closed = asyncio.Event()
    add_waiter = getattr(session, "add_close_waiter", None)
    remove_waiter = getattr(session, "remove_close_waiter", None)
    if callable(add_waiter):
        add_waiter(loop, closed)
    try:
        while True:
            try:
                has_event, event = await _next_session_event(session, closed, HEARTBEAT_INTERVAL)
                if has_event:
                    internal_logger.debug(f"Streaming event for session {session.session_id}: {event}")
                    yield {KEY_DATA: json.dumps(event)}
                    continue
                if session_manager.get_session(session.session_id) is None and session.event_queue.empty():
                    break
                # Send heartbeat if no event in interval
                internal_logger.debug(f"Heartbeat for session {session.session_id}")
                yield {KEY_DATA: json.dumps(ExecutionEvent(
                    execution_id=EXECUTION_ID_HEARTBEAT,
                    status=STATUS_HEARTBEAT,
                    message="No new event, sending heartbeat"
                ).model_dump())}
            except AttributeError as attr_err:
                internal_logger.error(f"AttributeError in event streaming for session {session.session_id}: {attr_err}")
                yield {KEY_DATA: json.dumps(ExecutionEvent(
                    execution_id=EXECUTION_ID_UNKNOWN,
                    status=STATUS_ERROR,
                    message=f"AttributeError: {attr_err}"
                ).model_dump())}
                break
            except asyncio.CancelledError as cancel_err:
                internal_logger.warning(f"Event streaming cancelled for session {session.session_id}: {cancel_err}")
                yield {KEY_DATA: json.dumps(ExecutionEvent(
                    execution_id=EXECUTION_ID_UNKNOWN,
                    status=STATUS_CANCELLED,
                    message=f"Event streaming cancelled: {cancel_err}"
                ).model_dump())}
                raise
            except Exception as e:
                internal_logger.error(f"General error in event streaming for session {session.session_id}: {e}")
                yield {KEY_DATA: json.dumps(ExecutionEvent(
                    execution_id=EXECUTION_ID_UNKNOWN,
                    status=STATUS_ERROR,
                    message=f"Event streaming failed: {e}"
                ).model_dump())}
                break
    finally:
        if callable(remove_waiter):
            remove_waiter(loop, closed)


async def _close_settled_apps(targets: List[Session], deadline: float) -> None:
    """Close apps only on sessions without quarantined or still-running abandoned work within ``deadline``."""
    kill_request = ExecuteRequest(
        mode=MODE_KEYWORD,
        keyword=KEYWORD_CLOSE_AND_TERMINATE_APP,
        params=[],
    )
    for target in targets:
        if target.is_quarantined() or target.has_abandoned_work():
            continue
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            internal_logger.warning(
                "No settle budget left before closing app of session %s; skipping close keyword and terminating directly",
                target.session_id,
            )
            continue
        try:
            await asyncio.wait_for(
                _run_keyword_request(target.session_id, kill_request, allow_when_closing=True),
                timeout=remaining,
            )
        except asyncio.TimeoutError:
            target.begin_closing()
            await target.await_inflight(0.0)
            internal_logger.warning(
                "Timed out closing the app of session %s; quarantining and terminating anyway",
                target.session_id,
            )
        except Exception as e:
            internal_logger.warning(f"Could not close the app of session {target.session_id}; terminating it anyway: {e}")


async def _wait_bounded_stop(task: asyncio.Task[None], timeout_s: float, session_id: str) -> None:
    done, _ = await asyncio.wait({task}, timeout=max(0.0, timeout_s))
    if not done:
        internal_logger.warning(
            "Timed out waiting for session %s teardown; continuing cleanup in background",
            session_id,
        )
        return
    if not task.cancelled():
        exc = task.exception()
        if exc is not None:
            raise exc


@app.delete(
    "/v1/sessions/{session_id}/stop",
    response_model=TerminationResponse,
    responses={
        404: {"description": SESSION_NOT_FOUND},
    },
)
async def delete_session(session_id: str):
    """
    Close the session's app, then terminate the session and clean up its resources,
    even when the app does not close.
    """
    session = _caller_session(session_id)
    if not session:
        pending = _get_caller_pending_teardown(session_id)
        if pending is None:
            raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
        await _wait_bounded_stop(pending, _settle_timeout_s(), session_id)
        return TerminationResponse()
    existing = session.get_closing_task()
    if existing is not None:
        await _wait_bounded_stop(existing, _settle_timeout_s(), session_id)
        return TerminationResponse()

    whole = session is session.group or len(session.group.devices) <= 1
    prior_tasks = session.active_device_closing_tasks() if whole else []
    settle_s = _settle_timeout_s()
    deadline = time.monotonic() + settle_s
    started = session.group.session_id
    session.begin_closing(whole_group=whole)

    async def _perform_stop() -> None:
        try:
            if prior_tasks:
                _, pending_prior = await asyncio.wait(
                    prior_tasks,
                    timeout=max(0.0, deadline - time.monotonic()),
                )
                if pending_prior:
                    internal_logger.warning(
                        "Timed out waiting for prior device stops before closing %s",
                        session_id,
                    )
            targets = list(session.devices.values()) if session.devices else [session]
            await session.await_inflight(max(0.0, deadline - time.monotonic()), include_group=whole)
            await _close_settled_apps(targets, deadline)
            await _run_lifecycle(session_manager.terminate_session, session_id)
            _track_deferred_ownership(session, session_id, started)
            if prior_tasks:
                await asyncio.wait(prior_tasks)
            internal_logger.info(f"Terminated session: {session_id}")
        finally:
            with _owners_lock:
                _clear_teardown_task_locked(closing_task, session_id, started)
                if session_manager.get_session(started) is None and not _has_pending_teardown_locked(started):
                    _session_owners.pop(started, None)
            session.clear_closing_task(closing_task, whole_group=whole)

    closing_task = asyncio.create_task(_perform_stop())
    _stops.add(closing_task)
    closing_task.add_done_callback(_on_stop_done)
    session.set_closing_task(closing_task, whole_group=whole)
    _record_teardown_task(closing_task, session_id, started)
    floor = min(settle_s, 0.1) if settle_s > 0 else 0.05
    await _wait_bounded_stop(closing_task, max(0.0, deadline - time.monotonic()) + floor, session_id)
    return TerminationResponse()


def _step_session(session_id: str) -> Session:
    """The session a step may run on: it exists and is not the ID of a start call with devices."""
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    _refuse_devices_call(session)
    return session


app.include_router(locator_routes.router(_step_session, _sharing))
