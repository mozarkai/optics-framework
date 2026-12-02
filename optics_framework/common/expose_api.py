import base64
import csv
import io
import json
import math
import os
import re
import shutil
import tempfile
import uuid
import inspect
import asyncio
import enum
import threading
import warnings
import hashlib
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Optional, Dict, Any, List, cast, Callable, Tuple, NamedTuple
from fastapi import FastAPI, HTTPException, Query, Body
from fastapi import status
from pydantic import BaseModel, ValidationError
from sse_starlette.sse import EventSourceResponse
from optics_framework.common.session_manager import (
    SessionManager, Session, SessionNotPublished, StartNotKept, bind_close_accounting, bind_publisher,
    publishing, session_owner,
)
from optics_framework.common.models import ApiData, ElementData, ModuleData, parse_popup_rules
from optics_framework.common.execution import (
    ExecutionEngine,
    ExecutionParams,
)
from optics_framework.common.logging_config import internal_logger, reconfigure_logging, redact_secret_values, use_secrets
from optics_framework.common import http_guard
from optics_framework.common.image_decode import image_size
from optics_framework.common import fallback
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.config_handler import Config, DependencyConfig, env_names
from optics_framework.common.caller_policy import refuse_local_capabilities
from optics_framework.common.runner.data_reader import csv_rows, elements_from_rows, modules_from_rows
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.common.runner.keyword_register import keyword_not_found
from optics_framework.common.runner.step_params import is_keyword_param, refuse_store_as
from optics_framework.common.utils import _is_list_type, encode_numpy_to_base64, redact_url
from optics_framework.api import Verifier
from optics_framework.api.keywords import KEYWORD_SOURCES, build_keywords
from optics_framework.api.flow_control import reads_environment
from optics_framework.helper.execute import discover_templates
from optics_framework.helper.version import VERSION

session_manager = SessionManager()


async def _sweep_sessions() -> None:
    """Close published sessions on a thread of their own, not behind construction workers."""
    loop = asyncio.get_running_loop()
    finished: asyncio.Future = loop.create_future()

    def run() -> None:
        try:
            session_manager.terminate_all()
        except Exception as exc:
            loop.call_soon_threadsafe(finished.set_exception, exc)
            return
        loop.call_soon_threadsafe(finished.set_result, None)

    threading.Thread(target=run, name="optics-shutdown-sweep", daemon=False).start()
    await finished


@asynccontextmanager
async def _end_sessions_on_shutdown(_app: FastAPI):
    """Releases remote browsers and devices now instead of at their provider's idle timeout.

    Shutdown waits for session-construction cleanups, up to ``OPTICS_START_CLEANUP_TIMEOUT_S``
    (30 seconds). That bounds this wait only. It does not bound process exit: a worker still
    inside ``Session`` construction keeps running after the loop closes, and that worker closes
    whatever it built.
    """
    try:
        yield
    finally:
        # Give in-flight workers a chance to finish before sweeping sessions already published.
        # A worker still blocked when the wait ends closes its own session later.
        try:
            await _finish_start_cleanups()
        finally:
            await _sweep_sessions()


app = FastAPI(title="Optics Framework API", version="1.0", lifespan=_end_sessions_on_shutdown)

# Store last workspace hash per session for change detection
workspace_hashes: Dict[str, str] = {}

# --- API / HTTP messages ---
SESSION_NOT_FOUND = "Session not found"
MSG_ONLY_KEYWORD_MODE_SUPPORTED = "Only keyword mode with a keyword is supported"
MSG_INVALID_KEYWORD_REQUEST = "Invalid mode, missing keyword, or invalid template image"
MSG_KEYWORD_FAILED = "Keyword execution failed"
MSG_INVALID_API_DATA = "Invalid api_data:"
MSG_SESSION_CREATION_FAILED = "Session creation failed:"
MSG_NOT_AUTHENTICATED = "Not authenticated"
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

http_guard.add_http_guards(app)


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

    modules_csv: str = ""
    elements_csv: str = ""


class AppiumSettingsUpdate(BaseModel):
    """Request model for changing Appium settings of a running session."""

    settings: Dict[str, Any]


class TemplateUploadRequest(BaseModel):
    """Request model for uploading a template image to a session."""

    name: str
    image_base64: str


class SessionResponse(BaseModel):
    """
    Response model for session creation.
    """

    session_id: str
    driver_id: Optional[str] = None
    status: str = STATUS_CREATED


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
    # The keyword takes store_as: it returns a value worth keeping.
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


def _refuse_env_references(name: str, url: str | None, capabilities: dict[str, Any]) -> None:
    """A remote caller must not choose which server env var is read and where it is sent."""
    headers = capabilities.get("headers")
    values = [url, *(headers.values() if isinstance(headers, dict) else [])]
    if any(env_names(str(value)) for value in values if value):
        raise OpticsError(Code.E0501, f"{name}: $NAME references are only read from a project's config.yaml; send the value")


def _refuse_unknown_dongle(capabilities: dict[str, Any], enabled: bool) -> None:
    """A remote session names a plugged-in airhand dongle by its serial: a port, or any other serial, opens a server device."""
    if "port" in capabilities:
        raise OpticsError(Code.E0501, "ble: a remote session names the dongle by its serial, not a port")
    serial = capabilities.get("serial")
    if serial is None or not enabled:
        return
    try:
        from airhand import serial_numbers
    except ImportError as exc:
        raise OpticsError(Code.E0501, "ble: airhand cannot list the plugged-in dongles; install optics-framework[ble]") from exc
    if str(serial) not in serial_numbers():
        raise OpticsError(Code.E0501, f"ble: no plugged-in airhand dongle has the serial {serial}")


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
    popup_rules: List[Dict[str, Any]] = []
    modules_csv: str = ""  # module_name,module_step,param_n rows, for a popup rule that runs a module
    elements_csv: str = ""  # Element_Name,Element_ID rows those modules name
    permissions: Dict[str, Literal["allow", "deny"]] = {}  # Android only, applied as the session starts
    api_data: Optional[Dict[str, Any]] = None  # Inline API definitions only; file path not supported in REST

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
        if pname == "self" or param.kind is param.KEYWORD_ONLY:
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
                returns=getattr(meth, "_stores_result", False),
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
DEFAULT_LLM_PROVIDER = "gemini"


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


async def _end_after(launch: Optional[asyncio.Future], session_id: str) -> None:
    """End the session when its launch is over: a launch that a cancelled request left running opens the driver late."""
    if launch:
        await asyncio.gather(launch, return_exceptions=True)
    await asyncio.to_thread(session_manager.terminate_session, session_id)


_START_CLEANUP_TIMEOUT_S = 30.0
_ENV_START_CLEANUP_TIMEOUT = "OPTICS_START_CLEANUP_TIMEOUT_S"

_on_start_abandoned: Callable[[], None] | None = None
_on_cleanup_scheduled: Callable[[], None] | None = None
_on_cleanup_done: Callable[[], None] | None = None
_on_shutdown_waiting: Callable[[], None] | None = None
_after_published: Callable[[], Any] | None = None
_on_published: Callable[[], None] | None = None
_on_operation: Callable[["StartOperation"], None] | None = None
_before_workspace_emit: Callable[[], Any] | None = None
_on_revoke_closed: Callable[[], None] | None = None
_revoke_threads: set[threading.Thread] = set()


def _signal_abandoned() -> None:
    hook = _on_start_abandoned
    if hook is not None:
        hook()


def _signal_cleanup_done() -> None:
    hook = _on_cleanup_done
    if hook is not None:
        hook()


def _finish_worker(task: asyncio.Task) -> None:
    """Retrieve the construction task's outcome. The worker thread has already finished."""
    _worker_tasks.discard(task)
    operation = getattr(task, "optics_start", None)
    if task.cancelled():
        internal_logger.warning("Session start task was cancelled before the worker finished")
        return
    failure = task.exception()
    if failure is not None:
        internal_logger.warning("Session start task failed: %s", failure)
        if operation is not None:
            operation.abandon_unstarted(failure)


_cleanup_tasks: set[asyncio.Task] = set()
_worker_tasks: set[asyncio.Task] = set()


def _cleanup_timeout_s() -> float:
    """How long the lifespan waits for a cancelled start's worker. Not a process-exit deadline."""
    raw = os.environ.get(_ENV_START_CLEANUP_TIMEOUT, "").strip()
    if not raw:
        return _START_CLEANUP_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        internal_logger.warning("%s is not a number; waiting %s seconds", _ENV_START_CLEANUP_TIMEOUT, _START_CLEANUP_TIMEOUT_S)
        return _START_CLEANUP_TIMEOUT_S
    if not math.isfinite(value) or value < 0:
        internal_logger.warning(
            "%s must be a finite number that is not negative; waiting %s seconds",
            _ENV_START_CLEANUP_TIMEOUT, _START_CLEANUP_TIMEOUT_S,
        )
        return _START_CLEANUP_TIMEOUT_S
    return value


def _schedule(work) -> None:
    """Run cleanup outside the cancelled request. Awaiting it there raises before the work finishes.

    The task stays in ``_cleanup_tasks`` until it ends, so shutdown can wait for it. Cancelling the
    request does not cancel this task.
    """
    task = asyncio.get_running_loop().create_task(work)
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)
    hook = _on_cleanup_scheduled
    if hook is not None:
        hook()


async def _finish_start_cleanups() -> None:
    """Wait for cancelled starts' workers to finish. Nothing to do returns at once.

    The wait is bounded by ``OPTICS_START_CLEANUP_TIMEOUT_S`` (30 seconds). That bounds the
    lifespan wait, not process exit. Tasks still running are left running: cancelling one would
    not stop its worker, and the worker still closes what it built. Shutdown then closes every
    session already in the registry.
    """
    tasks = {task for task in _cleanup_tasks if not task.done()}
    if not tasks:
        return
    if _on_shutdown_waiting is not None:
        _on_shutdown_waiting()
    limit = _cleanup_timeout_s()
    try:
        async with asyncio.timeout(limit):
            done, pending = await asyncio.wait(tasks)
    except TimeoutError:
        done = {task for task in tasks if task.done()}
        pending = tasks - done
    for task in done:
        if task.cancelled():
            continue
        failure = task.exception()
        if failure is not None:
            internal_logger.warning("Session start cleanup failed: %s", failure)
    if pending:
        internal_logger.warning(
            "%s session start cleanup(s) still running after %s seconds; shutdown is continuing",
            len(pending), limit,
        )


async def _pause_after_publish() -> None:
    hook = _after_published
    if hook is None:
        return
    result = hook()
    if inspect.isawaitable(result):
        await result


def _start_parts(config: SessionConfig):
    """The objects a new session is built from. Raises before a worker exists."""
    _warn_on_start(config)
    normalized = config.normalize_sources()
    if config.project_path and not server_reads_allowed:
        raise OpticsError(Code.E0501, "project_path names a server folder; upload templates with POST /v1/sessions/{session_id}/templates instead")
    ai_self_heal, llm_models = _resolve_self_heal_settings(config)
    session_config = Config(
        remote_caller=not server_reads_allowed,
        driver_sources=normalized.get(KEY_DRIVER_SOURCES, []),
        elements_sources=normalized.get(KEY_ELEMENTS_SOURCES, []),
        text_detection=normalized.get(KEY_TEXT_DETECTION, []),
        image_detection=normalized.get(KEY_IMAGE_DETECTION, []),
        llm_models=llm_models,
        ai_self_heal=ai_self_heal,
        project_path=config.project_path,
        log_level=LOG_LEVEL_DEBUG,
        save_captures=False,  # do not save screenshots or pagesource when using `optics serve`
        strict_element_match=bool(config.strict_element_match),
        popup_rules=parse_popup_rules(config.popup_rules),
        permissions=config.permissions,
    )
    templates = discover_templates(config.project_path) if config.project_path else None
    modules, elements = _read_session_modules(config.modules_csv, config.elements_csv)
    return normalized, session_config, modules, elements, _session_apis(config), templates


class _Phase(enum.Enum):
    """Who owns an in-flight session start, and whether its reservation is still held."""

    CONSTRUCTING = "constructing"
    PUBLISHED = "published"
    ABANDONED = "abandoned"
    CLEANING = "cleaning"
    CLEANED = "cleaned"
    OWNED = "owned"


class StartOperation:
    """One session start. The worker closes an abandoned start; the request never releases early.

    The request can mark the operation abandoned while the worker is still in ``Session``
    construction. The worker looks again before and after publication. Exactly one side releases
    the reservation, and only after construction has finished or failed. A loop closing underneath
    the worker does not release the slot or leave the session published. Cancelling the request
    does not cancel the construction task, and that task is kept until the worker thread returns.
    """

    def __init__(self, caller: str | None) -> None:
        self.caller = caller
        self._lock = threading.Lock()
        self._phase = _Phase.CONSTRUCTING
        self._held = True
        self._worker_cleans = True
        self._request_owns_failure = False
        self._session: Session | None = None
        self._session_id: str | None = None
        self._published = False
        self._handoff = threading.Event()
        self.finished = threading.Event()
        self._ready: asyncio.Future | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._worker: asyncio.Task | None = None
        self._entered = False

    def retain_worker(self, task: asyncio.Task) -> None:
        """Hold the construction task until it finishes. Dropping it early lets the loop collect it."""
        self._worker = task
        setattr(task, "optics_start", self)
        _worker_tasks.add(task)
        task.add_done_callback(_finish_worker)

    def abandon_unstarted(self, exc: Exception, *, deliver: bool = True) -> None:
        """The worker never began. Unblock the request and release its slot once.

        A callable still queued in the executor finds the start already cleaned and does not publish.
        ``deliver`` is false when the caller raises ``exc`` itself: nobody is waiting on ``ready``.
        """
        with self._lock:
            if self._entered:
                return
            release = self._held
            self._held = False
            waiting = deliver and self._phase == _Phase.CONSTRUCTING
            self._phase = _Phase.CLEANED
            self.finished.set()
        if release:
            http_guard.release_reservation(self.caller)
        _signal_cleanup_done()
        if waiting:
            self._deliver(None, exc)

    def _claim_worker(self) -> bool:
        """False when this start was already cleaned. A cancel while the worker was queued still finishes.

        ``CLEANED`` means submission failed and ``abandon_unstarted`` already released the slot.
        ``ABANDONED`` means the request left first: this worker still has to close and set ``finished``.
        """
        with self._lock:
            if self._phase not in (_Phase.CONSTRUCTING, _Phase.ABANDONED):
                return False
            self._entered = True
            return True

    def bind(self, loop: asyncio.AbstractEventLoop, ready: asyncio.Future) -> None:
        self._loop = loop
        self._ready = ready

    def allow(self, session: Session, published: bool) -> bool:
        """Publication gate. False means the worker must close ``session`` and not leave it visible."""
        with self._lock:
            self._session = session
            self._session_id = session.session_id
            self._published = published
            if self._loop is not None:
                session.note_stream_loop(self._loop)
            if self._phase in (_Phase.ABANDONED, _Phase.CLEANING):
                self._phase = _Phase.CLEANING
                return False
            if published:
                self._phase = _Phase.PUBLISHED
            return True

    def mark_abandoned(self) -> str:
        """Record that the request has left. ``worker`` or ``request`` names who closes the session."""
        release_now = False
        with self._lock:
            phase = self._phase
            if phase in (_Phase.ABANDONED, _Phase.CLEANING, _Phase.CLEANED):
                duty = "none"
            elif phase == _Phase.CONSTRUCTING and self._request_owns_failure:
                duty = "none"
                release_now = self._held
                self._held = False
                self._phase = _Phase.CLEANED
                self.finished.set()
            elif phase == _Phase.CONSTRUCTING:
                self._phase = _Phase.ABANDONED
                self._handoff.set()
                duty = "worker"
            elif phase == _Phase.PUBLISHED:
                self._phase = _Phase.CLEANING
                self._handoff.set()
                duty = "worker"
            else:
                self._phase = _Phase.CLEANING
                duty = "request"
        if release_now:
            http_guard.release_reservation(self.caller)
            _signal_cleanup_done()
        return duty

    def claim(self) -> bool:
        """Take the published session into the normal lifecycle. False: the worker is closing it."""
        with self._lock:
            if self._phase != _Phase.PUBLISHED:
                return False
            self._phase = _Phase.OWNED
            self._worker_cleans = False
            self._handoff.set()
            return True

    def _absorb_transferred(self) -> None:
        """A published session already counts as active or closing. Do not release its pending slot again."""
        session = self._session
        if session is None or not session.reservation_transferred:
            return
        with self._lock:
            self._held = False

    def release_for_request(self) -> None:
        """Release the reservation if this request still owns it. A worker cleanup already did not."""
        self._absorb_transferred()
        with self._lock:
            if not self._held or self._phase in (_Phase.ABANDONED, _Phase.CLEANING, _Phase.CLEANED):
                return
            self._held = False
            failed = self._phase != _Phase.OWNED
            if failed:
                self._phase = _Phase.CLEANED
                self.finished.set()
        http_guard.release_reservation(self.caller)

    def was_revoked(self) -> bool:
        """True when revocation took this session after it was built and before the request answered."""
        session = self._session
        return session is not None and session.was_revoked()

    def note_request_closed(self) -> None:
        """The request already terminated a session it owned. Do not release the reservation again."""
        with self._lock:
            if self._phase == _Phase.CLEANED:
                return
            self._phase = _Phase.CLEANED
        _signal_cleanup_done()
        self.finished.set()

    def _construct(self, caller: str | None, session_config: Config, modules, elements, apis, templates) -> None:
        """Construct on this worker. Abandonment is applied here, including after the loop has closed."""
        if not self._claim_worker():
            return
        try:
            with session_owner(caller), publishing(self.allow):
                try:
                    session_id = session_manager.create_session(
                        session_config,
                        test_cases=None,
                        modules=modules,
                        elements=elements,
                        apis=apis,
                        templates=templates,
                    )
                except StartNotKept as rejected:
                    self._session = rejected.session
                    self._session_id = rejected.session.session_id
                    self._published = rejected.published
                    self._close()
                    self._finish_cleanup()
                    self._deliver(None)
                    return
                except SessionNotPublished as exc:
                    self._fail(exc)
                    return
                except Exception as exc:
                    self._fail(exc)
                    return
            if self._take_back_now(session_id):
                self._close()
                self._finish_cleanup()
                self._deliver(None)
                return
            hook = _on_published
            if hook is not None:
                hook()
            self._deliver(session_id)
            if self._handed_back():
                self._published = True
                self._close()
                self._finish_cleanup()
            else:
                self.finished.set()
        except Exception as exc:
            internal_logger.warning("Session start worker failed: %s", exc)
            with self._lock:
                settled = self._phase in (_Phase.OWNED, _Phase.CLEANING, _Phase.CLEANED)
            if not settled:
                self._fail(exc)

    async def watch(self) -> None:
        """Lifespan wait. Cancelling this task does not release the reservation or stop the worker.

        The wait runs on its own thread, so a saturated default executor cannot postpone shutdown.
        """
        loop = asyncio.get_running_loop()
        finished: asyncio.Future = loop.create_future()

        def wait() -> None:
            self.finished.wait()

            def mark() -> None:
                if not finished.done():
                    finished.set_result(None)

            try:
                loop.call_soon_threadsafe(mark)
            except RuntimeError:
                return

        threading.Thread(target=wait, name="optics-start-watch", daemon=False).start()
        await finished

    def _take_back_now(self, session_id: str) -> bool:
        with self._lock:
            self._session_id = session_id
            if self._phase == _Phase.CLEANING:
                self._published = True
                return True
            if self._phase == _Phase.ABANDONED:
                self._phase = _Phase.CLEANING
                self._published = True
                return True
            if self._phase == _Phase.CONSTRUCTING:
                self._phase = _Phase.PUBLISHED
            return False

    def _handed_back(self) -> bool:
        self._handoff.wait()
        with self._lock:
            return self._worker_cleans and self._phase == _Phase.CLEANING

    def _fail(self, exc: Exception) -> None:
        with self._lock:
            abandoned = self._phase == _Phase.ABANDONED
            if abandoned:
                self._phase = _Phase.CLEANING
            else:
                self._request_owns_failure = True
        if abandoned:
            internal_logger.warning("Abandoned session start failed before it was published: %s", exc)
            self._finish_cleanup()
            self._deliver(None)
        else:
            self._deliver(None, exc)
            self.finished.set()

    def _close(self) -> None:
        try:
            if self._session is None and not self._published:
                return
            if self._published and self._session_id is not None:
                session_manager.terminate_session(self._session_id)
            elif self._session is not None:
                session_manager.discard_unpublished(self._session)
        except Exception as exc:
            internal_logger.warning("Could not close the session an abandoned start built: %s", exc)

    def _finish_cleanup(self) -> None:
        self._absorb_transferred()
        with self._lock:
            release = self._held
            self._held = False
            self._phase = _Phase.CLEANED
        if release:
            http_guard.release_reservation(self.caller)
        _signal_cleanup_done()
        self.finished.set()

    def _deliver(self, result: str | None, exc: Exception | None = None) -> None:
        loop, ready = self._loop, self._ready
        if loop is None or ready is None:
            return

        def put() -> None:
            if ready.done():
                return
            if exc is not None:
                ready.set_exception(exc)
            else:
                ready.set_result(result)

        try:
            loop.call_soon_threadsafe(put)
        except RuntimeError:
            # The loop is gone. The worker still closes the session and releases the reservation.
            pass


async def _launch_new_session(session_id: str):
    """Open the app on a session this start just published. The HTTP routes keep their own check."""
    request = ExecuteRequest(mode=MODE_KEYWORD, keyword=KEYWORD_LAUNCH_APP, params=[])
    return await execute_in_process(session_id, request)


async def _finish_start(
    operation: StartOperation, session_id: str, session_config: Config, normalized,
) -> "SessionResponse":
    launch: Optional[asyncio.Future] = None
    try:
        reconfigure_logging(session_config)
        internal_logger.info("Created session %s with sources: %s", session_id, _loggable(normalized))
        launch = asyncio.ensure_future(_launch_new_session(session_id))
        driver_session = await asyncio.shield(launch)
    except asyncio.CancelledError:
        # Stay on this request until the launch has finished and the driver is closed.
        await asyncio.shield(asyncio.ensure_future(_end_after(launch, session_id)))
        operation.note_request_closed()
        raise
    except BaseException:
        # The caller never gets this id, so nothing else can end the session.
        await _end_after(launch, session_id)
        operation.note_request_closed()
        raise
    if operation.was_revoked():
        operation.note_request_closed()
        raise HTTPException(status_code=401, detail=MSG_NOT_AUTHENTICATED, headers={"WWW-Authenticate": "Bearer"})
    return SessionResponse(session_id=session_id, driver_id=(driver_session.data or {}).get(KEY_RESULT))


def _fail_start(exc: Exception) -> HTTPException:
    internal_logger.error(f"Failed to create session: {exc}")
    if isinstance(exc, OpticsError):
        return HTTPException(status_code=exc.status_code, detail=exc.to_payload(include_status=True))
    return HTTPException(status_code=500, detail=f"{MSG_SESSION_CREATION_FAILED} {plain(exc)}")


def _abandon_unclaimed(operation: StartOperation) -> None:
    """The request left before it owned the session. The worker closes it and releases the slot."""
    if operation.mark_abandoned() == "worker":
        _schedule(operation.watch())
    _signal_abandoned()


async def _run_claimed(operation: StartOperation, session_id: str, prepared) -> "SessionResponse":
    """The session is in the normal lifecycle. A later cancel closes it without releasing twice."""
    operation.release_for_request()
    if operation.was_revoked():
        operation.note_request_closed()
        raise HTTPException(status_code=401, detail=MSG_NOT_AUTHENTICATED, headers={"WWW-Authenticate": "Bearer"})
    try:
        await _pause_after_publish()
        return await _finish_start(operation, session_id, prepared[1], prepared[0])
    except asyncio.CancelledError:
        if operation.mark_abandoned() == "request":
            await asyncio.shield(asyncio.ensure_future(_end_after(None, session_id)))
            operation.note_request_closed()
        raise
    except HTTPException:
        raise
    except Exception as exc:
        raise _fail_start(exc) from exc


@app.post(
    "/v1/sessions/start",
    response_model=SessionResponse,
    responses={
        400: {"description": "Invalid API data in session config"},
        401: {"description": "The caller's credential was removed before the session was published"},
        404: {"description": "Session ended before the app launched"},
        429: {"description": "This caller already holds the maximum number of sessions"},
        500: {"description": "Session creation or app launch failed"},
    },
)
async def create_session(config: SessionConfig):
    """
    Create a new Optics session with the provided configuration.
    Returns the session ID if successful.
    """
    caller = http_guard.current_caller()
    if not http_guard.reserve_session(caller):
        raise HTTPException(status_code=429, detail="Session limit reached")
    try:
        prepared = _start_parts(config)
    except HTTPException:
        http_guard.release_reservation(caller)
        raise
    except Exception as exc:
        http_guard.release_reservation(caller)
        raise _fail_start(exc) from exc
    # The reservation stays with the worker until it publishes, fails, or closes an abandoned start.
    # Cancelling this request does not stop the worker, and does not release the slot while it runs.
    operation = StartOperation(caller)
    loop = asyncio.get_running_loop()
    ready: asyncio.Future = loop.create_future()
    operation.bind(loop, ready)
    try:
        worker = asyncio.ensure_future(asyncio.to_thread(operation._construct, caller, *prepared[1:]))
    except Exception as exc:
        operation.abandon_unstarted(exc, deliver=False)
        raise _fail_start(exc) from exc
    operation.retain_worker(worker)
    if _on_operation is not None:
        _on_operation(operation)
    try:
        session_id = await asyncio.shield(ready)
    except asyncio.CancelledError:
        _abandon_unclaimed(operation)
        raise
    except SessionNotPublished:
        operation.release_for_request()
        raise HTTPException(status_code=401, detail=MSG_NOT_AUTHENTICATED, headers={"WWW-Authenticate": "Bearer"})
    except Exception as exc:
        operation.release_for_request()
        raise _fail_start(exc) from exc
    if not session_id or not operation.claim():
        raise asyncio.CancelledError()
    return await _run_claimed(operation, session_id, prepared)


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
    param_is_list: Dict[str, bool]
    keyword_only: dict[str, str]


def _keyword_execution_params(
    session_id: str, keyword: str, param_list: List[str], keyword_only: dict[str, str] | None = None
) -> ExecutionParams:
    """Build ExecutionParams for a single keyword run."""
    return ExecutionParams(
        session_id=session_id,
        mode=MODE_KEYWORD,
        keyword=keyword,
        params=param_list,
        keyword_only=keyword_only or {},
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
    Uses name when it contains only safe chars [a-zA-Z0-9_.-] and no path-like content.
    Raises ValueError for path-like or otherwise invalid names (we do not allow them).
    """
    if "/" in name or "\\" in name or ".." in name:
        raise ValueError("Template name must not contain path segments (/, \\, ..)")
    stem = re.sub(r"[^a-zA-Z0-9_.-]", "_", name).strip("._")
    if not stem or stem in (".", ".."):
        raise ValueError("Template name is invalid or reserved")
    if len(stem) > 200:
        raise ValueError("Template name is too long")
    return stem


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
    param_is_list: Dict[str, bool] = {}
    for param_name in all_param_names:
        param = sig.parameters[param_name]
        is_list_param = _is_list_type(param.annotation)
        param_is_list[param_name] = is_list_param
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
        param_is_list=param_is_list,
        keyword_only={name: _one_value(name, params[name]) for name in _keyword_only_names(method) if name in params},
    )


def _build_positional_normalized(
    params: List[str | List[str]]
) -> List[List[str]]:
    """Normalize positional params to list-of-lists for fallback combos."""
    return [_normalize_param_value(f"param_{i}", p) for i, p in enumerate(params)]


def _combo_to_positional_named(
    combo: tuple,
    ctx: _NamedParamsContext,
) -> List[str]:
    """Map one named-param combo to positional args in method order, up to the last given one, so the rest keep their defaults."""
    combo_dict = dict(zip(ctx.provided_param_names, combo))
    given = [i for i, name in enumerate(ctx.all_param_names) if name in combo_dict]
    out: List[str] = []
    for param_name in ctx.all_param_names[: given[-1] + 1 if given else 0]:
        if param_name in combo_dict:
            out.append(combo_dict[param_name])
        elif param_name in ctx.param_defaults:
            default_val = ctx.param_defaults[param_name]
            if ctx.param_is_list.get(param_name, False) and isinstance(default_val, list):
                out.append(json.dumps(default_val))
            else:
                out.append(default_val if isinstance(default_val, str) else str(default_val))
    return out


async def _try_combos_named(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    ctx: _NamedParamsContext,
) -> Any:
    """Try the named-param combos in order; return the first success."""
    async def attempt(combo: tuple) -> Any:
        args = _combo_to_positional_named(combo, ctx)
        return await engine.execute(_keyword_execution_params(session_id, keyword, args, ctx.keyword_only))

    return await fallback.run_async(ctx.normalized_param_lists, attempt, f"keyword '{keyword}'")


async def _try_combos_positional(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    normalized_param_lists: List[List[str]],
    keyword_only: dict[str, str],
) -> Any:
    """Try the positional combos in order; return the first success."""
    async def attempt(combo: tuple) -> Any:
        return await engine.execute(_keyword_execution_params(session_id, keyword, list(combo), keyword_only))

    return await fallback.run_async(normalized_param_lists, attempt, f"keyword '{keyword}'")


def _one_value(name: str, value: str | List[str]) -> str:
    if not isinstance(value, str):
        raise ValueError(f"'{name}' takes one value, not a list")
    return value


def _keyword_only_names(method: Callable[..., Any]) -> set[str]:
    return {p.name for p in inspect.signature(method).parameters.values() if p.kind is inspect.Parameter.KEYWORD_ONLY}


def _keyword_only_tokens(method: Callable[..., Any], params: List[str | List[str]]) -> tuple[List[str | List[str]], dict[str, str]]:
    """Take the ``name=value`` params that name a keyword-only param, such as ``store_as``, out of the positional ones."""
    names = _keyword_only_names(method)
    positional: List[str | List[str]] = []
    keyword_only: dict[str, str] = {}
    for param in params:
        key, _, value = param.partition("=") if isinstance(param, str) and is_keyword_param(param) else ("", "", "")
        if key.strip() in names:
            keyword_only[key.strip()] = value.strip()
        else:
            positional.append(param)
    return positional, keyword_only


def _reject_server_env_read(keyword_slug: str, params: Any) -> None:
    """Refuse ``Read Data`` ``ENV:NAME`` in any param: the server has no caller authentication, so
    honouring it would return any server environment variable to whoever asks."""
    if keyword_slug != "read_data":
        return
    values = params.values() if isinstance(params, dict) else params
    if any(reads_environment(item) for value in values for item in (value if isinstance(value, list) else [value])):
        raise OpticsError(Code.E0501, "Read Data ENV: is only available to project runs, not API callers")


async def _execute_keyword_with_fallback(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    params: List[str | List[str]] | Dict[str, str | List[str]],
    method: Callable[..., Any],
) -> Any:
    """Execute a keyword via ExecutionEngine, trying its params' fallback values as the CSV runner does."""
    refuse_store_as(keyword, method, [f"{name}=" for name in params] if isinstance(params, dict) else params)
    if isinstance(params, dict):
        ctx = _build_named_param_context(method, params)
        if ctx.normalized_param_lists or ctx.keyword_only:
            return await _try_combos_named(engine, session_id, keyword, ctx)
        params = []
    params, keyword_only = _keyword_only_tokens(method, params)
    fallback.check_arity(method, len(params), keyword)
    return await _try_combos_positional(engine, session_id, keyword, _build_positional_normalized(params), keyword_only)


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


async def _handle_execution_failure(
    e: Exception, session: Session, execution_id: str, keyword: str
) -> None:
    """Put FAIL event and raise HTTPException. Never returns."""
    await session.event_queue.put(ExecutionEvent(
        execution_id=execution_id,
        status=STATUS_FAIL,
        message=f"{keyword}: {plain(e)}"
    ).model_dump())
    if isinstance(e, OpticsError):
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    raise HTTPException(status_code=500, detail=f"{MSG_EXECUTION_FAILED} {plain(e)}") from e


@app.post(
    "/v1/sessions/{session_id}/action",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
        500: {"description": MSG_KEYWORD_FAILED},
    },
)
async def execute_keyword(session_id: str, request: ExecuteRequest):
    """
    Execute a keyword in the specified session.
    Supports both positional and named parameters with fallback support.
    ``store_as`` keeps the result as ``${name}``: a ``store_as=name`` item of a params list, or the
    ``store_as`` key of a params map; only a keyword that returns a value takes it.
    Optional template_images: names to base64 image data for vision-based keywords.
    Returns execution status and result.
    """
    return await _execute_held(_session_for_caller(session_id), request)


async def execute_in_process(session_id: str, request: ExecuteRequest):
    """Run a keyword on a session this process already holds.

    HTTP routes use :func:`execute_keyword`, which checks the caller. This is only for that
    process (MCP, and the launch of a session the start request just published). A missing HTTP
    caller is not treated as an owner: :func:`execute_keyword` still rejects it.
    """
    session = session_manager.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    return await _execute_held(session, request)


async def _execute_held(session: Session, request: ExecuteRequest):
    session_id = session.session_id
    if request.mode != MODE_KEYWORD or not request.keyword:
        raise HTTPException(status_code=400, detail=MSG_ONLY_KEYWORD_MODE_SUPPORTED)  # NOSONAR delete_session turns this into a 500
    use_secrets(session.elements.secrets)

    engine = ExecutionEngine(session_manager)
    execution_id = str(uuid.uuid4())
    request_temp_dirs = await _setup_request_template_overrides(session, request.template_images)

    try:
        await session.event_queue.put(ExecutionEvent(
            execution_id=execution_id,
            status=STATUS_RUNNING,
            message=f"Starting keyword: {request.keyword}"
        ).model_dump())

        keywords = build_keywords(session)
        keywords.action_keyword._start_popup_run()

        keyword_slug = "_".join(request.keyword.split()).lower()
        method = keywords.keyword_map.get(keyword_slug)

        if not method:
            raise keyword_not_found(request.keyword, keywords.keyword_map)
        _reject_server_env_read(keyword_slug, request.params)

        result = await _execute_keyword_with_fallback(
            engine, session_id, request.keyword, request.params, method
        )

        await session.event_queue.put(ExecutionEvent(
            execution_id=execution_id,
            status=STATUS_SUCCESS,
            message=f"Keyword {request.keyword} executed successfully"
        ).model_dump())

        return ExecutionResponse(
            execution_id=execution_id,
            status=STATUS_SUCCESS,
            data={KEY_RESULT: result} if not isinstance(result, dict) else result
        )

    except Exception as e:
        await _handle_execution_failure(e, session, execution_id, request.keyword)
    finally:
        session.request_template_overrides.clear()
        for dir_path in request_temp_dirs:
            try:
                shutil.rmtree(dir_path, ignore_errors=True)
            except OSError as e:
                internal_logger.warning(
                    "Failed to remove request template directory %s: %s", dir_path, e
                )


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
    session = _session_for_caller(session_id)
    try:
        raw = _decode_template_base64(body.image_base64)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{MSG_INVALID_BASE64_IMAGE} {e}") from e
    base_dir = session._session_dir
    os.makedirs(base_dir, exist_ok=True)
    try:
        safe_stem = _safe_template_filename(body.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    path = os.path.join(base_dir, f"{safe_stem}{TEMPLATE_EXT_PNG}")
    await asyncio.to_thread(_write_bytes_to_path, path, raw)
    session.inline_templates[body.name] = path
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
    session = _session_for_caller(session_id)
    try:
        modules, elements = _read_session_modules(body.modules_csv, body.elements_csv)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    session.modules = modules
    if isinstance(session.elements, ElementData):
        session.elements.elements.update(elements.elements)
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
    session = _session_for_caller(session_id)
    try:
        session.config.popup_rules = parse_popup_rules(body.popup_rules)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    return {"popup_rules": len(session.config.popup_rules)}


@app.put(
    "/v1/sessions/{session_id}/appium_settings",
    responses={
        400: {"description": "The session's driver cannot change Appium settings"},
        404: {"description": SESSION_NOT_FOUND},
        500: {"description": "The device refused the settings"},
    },
)
async def update_appium_settings(session_id: str, body: AppiumSettingsUpdate):
    """
    Change Appium settings of the running session, for example the iOS
    ``autoClickAlertSelector`` that answers system alerts as they appear.
    """
    session = _session_for_caller(session_id)
    driver = session.driver.active_instance if session.driver else None
    update = getattr(driver, "update_appium_settings", None)
    if update is None:
        raise HTTPException(status_code=400, detail="The session's driver cannot change Appium settings.")
    try:
        await asyncio.to_thread(update, body.settings)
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
    session = _session_for_caller(session_id)
    try:
        api_data = _parse_api_data_to_model(body)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"{MSG_INVALID_API_DATA} {e}",
        ) from e
    session.apis = api_data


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
    session = _session_for_caller(session_id)
    elements = session.elements
    return {"variables": dict(elements.elements)}

@app.get(
    "/v1/sessions/{session_id}/elements",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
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
    session = _session_for_caller(session_id)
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
    session = _session_for_caller(session_id)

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


async def _capture_source_safe(verifier: Verifier) -> str:
    """Capture pagesource, returning empty string on failure."""
    try:
        source = await asyncio.to_thread(verifier.capture_pagesource)
        return source or ""
    except Exception as e:
        internal_logger.warning(f"Failed to capture pagesource: {e}")
        return ""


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
        verifier = session.optics.build(Verifier)

        # Capture one frame and derive both the returned image and the element bounds
        # from it, so bounds are scaled to the exact screenshot pixel space the client
        # renders (see Verifier._collect_interactive_elements).
        screenshot_np = await asyncio.to_thread(verifier._safe_capture_screenshot_np)
        elements = await asyncio.to_thread(
            verifier._collect_interactive_elements, filter_config, screenshot_np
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
            workspace_data[KEY_SOURCE] = await _capture_source_safe(verifier)

        return workspace_data
    except Exception as e:
        internal_logger.error(f"Error gathering workspace data: {e}")
        return _empty_workspace_data(include_source)

def _workspace_still_live(session: Session) -> bool:
    """The same session object is still the one a caller can obtain."""
    return session_manager.get_session(session.session_id) is session


async def _capture_live_frame(session: Session, include_source: bool, filter_config: Optional[List[str]]):
    """One frame, or None when the session was removed or replaced before it can be sent."""
    if session_manager.get_session(session.session_id) is None:
        internal_logger.warning(f"Session {session.session_id} no longer exists, ending workspace stream")
        return None
    workspace_data = await _gather_workspace_data(session, include_source, filter_config)
    await _pause_before_workspace_emit()
    if _workspace_still_live(session):
        return workspace_data
    internal_logger.warning(
        "Session %s ended while its workspace frame was captured; discarding that frame",
        session.session_id,
    )
    return None


async def _pause_before_workspace_emit() -> None:
    hook = _before_workspace_emit
    if hook is None:
        return
    result = hook()
    if inspect.isawaitable(result):
        await result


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

    while True:
        try:
            workspace_data = await _capture_live_frame(session, include_source, filter_config)
            if workspace_data is None:
                break

            # Compute hash for change detection
            current_hash = _compute_workspace_hash(workspace_data)
            last_hash = workspace_hashes.get(session.session_id)

            # Only emit if data changed
            if last_hash is None or current_hash != last_hash:
                workspace_hashes[session.session_id] = current_hash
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

def _stream_live(session: Session) -> bool:
    """The stream may send only while this same session is still registered."""
    return session_manager.get_session(session.session_id) is session and not session.was_revoked()


def _wake_event_stream(session: Session) -> None:
    """Unblock a stream waiting on the queue. ``None`` is not an event.

    The queue belongs to the loop that serves the stream. Revocation can run on a worker thread.
    """
    def put() -> None:
        session.event_queue.put_nowait(None)

    loop = getattr(session, "_stream_loop", None)
    if loop is None:
        try:
            put()
        except RuntimeError:
            return
        return
    try:
        loop.call_soon_threadsafe(put)
    except RuntimeError:
        return


def _sse(payload: dict) -> dict:
    return {KEY_DATA: json.dumps(payload)}


async def _await_stream_event(session: Session) -> tuple[dict | None, bool]:
    """The next SSE frame, and whether the stream stops after it. No frame means stop now."""
    heartbeat_s = 15
    try:
        async with asyncio.timeout(heartbeat_s):
            event = await session.event_queue.get()
        if not _stream_live(session) or event is None:
            return None, True
        internal_logger.debug(f"Streaming event for session {session.session_id}: {event}")
        return _sse(event), False
    except TimeoutError:
        if not _stream_live(session):
            return None, True
        internal_logger.debug(f"Heartbeat for session {session.session_id}")
        frame = ExecutionEvent(
            execution_id=EXECUTION_ID_HEARTBEAT, status=STATUS_HEARTBEAT, message="No new event, sending heartbeat",
        )
        return _sse(frame.model_dump()), False
    except Exception as exc:
        internal_logger.error(f"Unexpected error while waiting for event: {exc}")
        frame = ExecutionEvent(
            execution_id=EXECUTION_ID_UNKNOWN, status=STATUS_ERROR,
            message=f"Unexpected error while waiting for event: {exc}",
        )
        return _sse(frame.model_dump()), True


async def event_generator(session: Session):
    """
    Generator for streaming execution events and heartbeats for a session.
    Yields events as SSE data.
    """
    while _stream_live(session):
        try:
            frame, stop = await _await_stream_event(session)
            if frame is not None:
                yield frame
            if stop:
                break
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
    _session_for_caller(session_id)
    kill_request = ExecuteRequest(
        mode=MODE_KEYWORD,
        keyword=KEYWORD_CLOSE_AND_TERMINATE_APP,
        params=[]
    )
    try:
        await execute_keyword(session_id, kill_request)
    except Exception as e:
        internal_logger.warning(f"Could not close the app of session {session_id}; terminating it anyway: {e}")
    session_manager.terminate_session(session_id)
    workspace_hashes.pop(session_id, None)
    internal_logger.info(f"Terminated session: {session_id}")
    return TerminationResponse()


def _session_for_caller(session_id: str) -> Session:
    """The session when this request may use it. A missing session and someone else's session look the same."""
    session = session_manager.get_session(session_id)
    owner = getattr(session, "caller_id", None) if session is not None else None
    if session is None or not http_guard.caller_may_access(owner):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    return session


def _sessions_for(caller: str) -> int:
    return sum(getattr(session, "caller_id", None) == caller for session in session_manager.sessions.values())


def finish_revocation_cleanup() -> None:
    """Wait for driver teardown that revocation already removed from the registry."""
    # Joined threads are discarded, so this walks a snapshot rather than the live set.
    for thread in [*_revoke_threads]:
        thread.join(5)
        if not thread.is_alive():
            _revoke_threads.discard(thread)


def _close_revoked_later(taken: list[Session]) -> None:
    """Stop drivers off the event-loop thread. The sessions are already invisible to HTTP."""

    def close() -> None:
        try:
            for session in taken:
                try:
                    session_manager.close_detached(session)
                except Exception as exc:
                    internal_logger.warning(
                        "Failed to end session %s after a credential change: %s", session.session_id, exc,
                    )
            hook = _on_revoke_closed
            if hook is not None:
                hook()
        finally:
            _revoke_threads.discard(threading.current_thread())

    thread = threading.Thread(target=close, name="optics-revoke-cleanup", daemon=False)
    _revoke_threads.add(thread)
    thread.start()


def _end_revoked(callers: set[str], drop_unowned: bool) -> None:
    taken: list[Session] = []
    # take() removes from the registry, so this walks a snapshot rather than the live map.
    for session in [*session_manager.sessions.values()]:
        owner = getattr(session, "caller_id", None)
        if owner in callers or (drop_unowned and not owner):
            session.mark_revoked()
            popped = session_manager.take(session.session_id)
            if popped is not None:
                taken.append(popped)
                workspace_hashes.pop(session.session_id, None)
            # The session is already out of the registry. A closed loop must not skip its teardown.
            _wake_event_stream(session)
    if taken:
        _close_revoked_later(taken)


http_guard.configure_sessions(_sessions_for, _end_revoked)
bind_publisher(http_guard.publish_session)
bind_close_accounting(http_guard.take_registered, http_guard.closing_session, http_guard.finish_closing)
