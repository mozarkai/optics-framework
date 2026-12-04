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
import warnings
import hashlib
import threading
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from typing import Annotated, Literal, Optional, Dict, Any, List, cast, Callable, Tuple, NamedTuple
from urllib.parse import parse_qsl, urlsplit
from weakref import WeakKeyDictionary
from fastapi import FastAPI, HTTPException, Query, Body
from fastapi import status
from pydantic import BaseModel, ValidationError
from sse_starlette.sse import EventSourceResponse
from optics_framework.common.session_manager import InMemorySessionStore, Session, SessionManager, SessionOwnedElsewhere, SessionStore
from optics_framework.common.models import ApiData, ElementData, ModuleData, SessionState, SessionStatus, parse_popup_rules
from optics_framework.common.execution import (
    ExecutionEngine,
    ExecutionParams,
)
from optics_framework.common.logging_config import SENSITIVE_PREFIX, internal_logger, is_secret_entry, reconfigure_logging, redact_secret_values, use_secrets
from optics_framework.common.http_guard import add_http_guards, api_callers, api_token, current_caller
from optics_framework.common.image_decode import image_size
from optics_framework.common import fallback
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.config_handler import Config, DependencyConfig, config_from, env_names
from optics_framework.common.caller_policy import refuse_local_capabilities
from optics_framework.common.runner.data_reader import csv_rows, elements_from_rows, modules_from_rows
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.common.runner.keyword_register import keyword_not_found
from optics_framework.common.utils import _is_list_type, encode_numpy_to_base64, redact_url
from optics_framework.api import Verifier
from optics_framework.api.keywords import KEYWORD_SOURCES, build_keywords
from optics_framework.api.flow_control import reads_environment
from optics_framework.helper.execute import discover_templates
from optics_framework.helper.version import VERSION

def _build_session_store() -> SessionStore:
    store_kind = os.environ.get("OPTICS_SESSION_STORE", "memory").strip().lower()
    if store_kind in ("", "memory", "inmemory"):
        return InMemorySessionStore()
    raise OpticsError(Code.E0503, message=f"Unsupported OPTICS_SESSION_STORE backend: {store_kind}")


session_manager = SessionManager(store=_build_session_store())


@asynccontextmanager
async def _end_sessions_on_shutdown(_app: FastAPI):
    """Releases remote browsers and devices now instead of at their provider's idle timeout."""
    _max_sessions_per_caller()  # a bad limit stops optics serve at start, not at its first session start
    try:
        yield
    finally:
        await asyncio.to_thread(session_manager.terminate_all)


app = FastAPI(title="Optics Framework API", version="1.0", lifespan=_end_sessions_on_shutdown)

# --- API / HTTP messages ---
SESSION_NOT_FOUND = "Session not found"
MSG_SESSION_OWNED_ELSEWHERE = "Session is owned by another instance"
MSG_SESSION_LIMIT_MISCONFIGURED = "The server's session limit is misconfigured"
MSG_ONLY_KEYWORD_MODE_SUPPORTED = "Only keyword mode with a keyword is supported"
MSG_INVALID_KEYWORD_REQUEST = "Invalid mode, missing keyword, or invalid template image"
MSG_KEYWORD_FAILED = "Keyword execution failed"
MSG_INVALID_API_DATA = "Invalid api_data:"
MSG_SESSION_CREATION_FAILED = "Session creation failed:"
MSG_EXECUTION_FAILED = "Execution failed:"
MSG_INVALID_BASE64_IMAGE = "Invalid base64 image data:"
MSG_SYNC_FAILED_DESC = "Failed to persist session state"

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
    ocr_while_waiting: Optional[bool] = None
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


def _session_quota_status(session_id: str) -> tuple[bool, bool]:
    cached = getattr(session_manager, "_local_runtimes", None)
    if cached is not None:
        if session_id in cached:
            return True, True
        store = getattr(session_manager, "store", None)
        if store is not None:
            state = store.get_state(session_id)
            if state is None or state.status == SessionStatus.TERMINATED:
                return False, False
            return True, False
        return False, False
    alive = session_manager.get_session(session_id) is not None
    return alive, alive


def _caller_owns_session(session_id: str, state: Optional[SessionState] = None) -> bool:
    if not _REST_REQUEST.get():
        return True
    caller = current_caller()
    with _owners_lock:
        has_local_owner = session_id in _session_owners
        local_owner = _session_owners.get(session_id)
    state_owner = state.metadata.get("owner_caller") if state is not None else None
    if has_local_owner:
        return local_owner == caller and state_owner in (None, caller)
    if caller is None:
        return state_owner is None
    return state_owner == caller


def _caller_session(session_id: str) -> Optional[Session]:
    """The session, unless another caller started it: to a caller, another caller's session does not exist."""
    session = _get_session_with_logging(session_id)
    state = getattr(session, "state", None) if session is not None else None
    if session is None or not _caller_owns_session(session_id, state if isinstance(state, SessionState) else None):
        return None
    return session


def _reserve_session(caller: Optional[str]) -> Optional[str]:
    """Count a session the caller is starting; when the caller already runs its limit, count nothing and say why."""
    if not _REST_REQUEST.get():
        return None
    limit = _max_sessions_per_caller()
    with _owners_lock:
        running = 0
        for sid, owner in list(_session_owners.items()):
            keep_owner, counts_running = _session_quota_status(sid)
            if not keep_owner:
                del _session_owners[sid]
            elif counts_running and owner == caller:
                running += 1
        running += _starting.get(caller, 0)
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
    if session_id and caller is not None:
        cached = getattr(session_manager, "_local_runtimes", None)
        sess = (cached or {}).get(session_id)
        if sess is not None and isinstance(getattr(sess, "state", None), SessionState):
            sess.state.metadata["owner_caller"] = caller


async def _abandon_start(creating: asyncio.Future, caller: Optional[str]) -> None:
    """End the session a start opens after its request is gone, then give the caller's place back."""
    try:
        late = (await asyncio.gather(creating, return_exceptions=True))[0]
        if isinstance(late, str):
            await asyncio.to_thread(session_manager.terminate_session, late)
    finally:
        _settle_session(caller, None)


async def _end_after(launch: Optional[asyncio.Future], session_id: str) -> None:
    """End the session when its launch is over: a launch that a cancelled request left running opens the driver late."""
    if launch:
        await asyncio.gather(launch, return_exceptions=True)
    await asyncio.to_thread(session_manager.terminate_session, session_id)


@app.post(
    "/v1/sessions/start",
    response_model=SessionResponse,
    responses={
        400: {"description": "Invalid API data in session config"},
        404: {"description": "Session ended before the app launched"},
        429: {"description": "The caller already runs the sessions OPTICS_MAX_SESSIONS_PER_CALLER allows"},
        500: {"description": "Session creation or app launch failed"},
    },
)
async def create_session(config: SessionConfig):
    """
    Create a new Optics session with the provided configuration.
    Returns the session ID if successful.
    """
    try:
        _warn_on_start(config)
        # Normalize incoming session config (supports deprecated string lists and new dict format)
        normalized = config.normalize_sources()
        driver_sources = normalized.get(KEY_DRIVER_SOURCES, [])
        elements_sources = normalized.get(KEY_ELEMENTS_SOURCES, [])
        text_detection = normalized.get(KEY_TEXT_DETECTION, [])
        image_detection = normalized.get(KEY_IMAGE_DETECTION, [])
        ai_self_heal, llm_models = _resolve_self_heal_settings(config)

        if config.project_path and not server_reads_allowed:
            raise OpticsError(Code.E0501, "project_path names a server folder; upload templates with POST /v1/sessions/{session_id}/templates instead")
        session_config = Config(
            remote_caller=not server_reads_allowed,
            driver_sources=driver_sources,
            elements_sources=elements_sources,
            text_detection=text_detection,
            image_detection=image_detection,
            llm_models=llm_models,
            ai_self_heal=ai_self_heal,
            project_path=config.project_path,
            log_level=LOG_LEVEL_DEBUG,
            save_captures=False,  # do not save screenshots or pagesource when using `optics serve`
            strict_element_match=bool(config.strict_element_match),
            ocr_while_waiting=config.ocr_while_waiting is not False,
            popup_rules=parse_popup_rules(config.popup_rules),
            permissions=config.permissions,
        )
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
            raise HTTPException(status_code=500, detail=MSG_SESSION_LIMIT_MISCONFIGURED) from e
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
        ))
        try:
            session_id = await asyncio.shield(creating)
        except BaseException:
            # A cancelled request leaves the thread opening the session, so its place stays taken until that ends.
            await asyncio.shield(asyncio.ensure_future(_abandon_start(creating, caller)))
            raise
        # Owned before the launch below, which runs as this caller.
        _settle_session(caller, session_id)
        launch: Optional[asyncio.Future] = None
        try:
            reconfigure_logging(session_config)
            internal_logger.info(
                "Created session %s with sources: %s",
                session_id,
                _loggable(normalized)
            )

            launch_request = ExecuteRequest(
                mode=MODE_KEYWORD,
                keyword=KEYWORD_LAUNCH_APP,
                params=[]
            )
            launch = asyncio.ensure_future(execute_keyword(session_id, launch_request))
            driver_session = await asyncio.shield(launch)
        except BaseException:
            # The caller never gets this id, so nothing else can end the session.
            await asyncio.shield(asyncio.ensure_future(_end_after(launch, session_id)))
            raise
        return SessionResponse(
            session_id=session_id,
            driver_id=(driver_session.data or {}).get(KEY_RESULT)
        )
    except HTTPException:
        raise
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
    param_is_list: Dict[str, bool]


def _keyword_execution_params(session_id: str, keyword: str, param_list: List[str]) -> ExecutionParams:
    """Build ExecutionParams for a single keyword run."""
    return ExecutionParams(
        session_id=session_id,
        mode=MODE_KEYWORD,
        keyword=keyword,
        params=param_list,
        runner_type=RUNNER_TYPE_KEYWORD,
        output=OutputMode.NONE,
        sync_state=False,
    )


def _decode_template_base64(value: str) -> bytes:
    """Decode base64 image bytes; supports raw base64 or data URL (data:...;base64,...)."""
    s = value.strip()
    if s.startswith(DATA_URL_PREFIX):
        idx = s.find(BASE64_SEPARATOR)
        if idx != -1:
            s = s[idx + len(BASE64_SEPARATOR):]
    data = base64.b64decode(s, validate=True)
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
    """Map one named-param combo to positional args in method order."""
    combo_dict = dict(zip(ctx.provided_param_names, combo))
    out: List[str] = []
    for param_name in ctx.all_param_names:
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
    element_pool = dict(zip(ctx.provided_param_names, ctx.normalized_param_lists)).get("element", ())

    async def attempt(combo: tuple) -> Any:
        if len(element_pool) > 1:
            fallback.bind_alternatives("element", element_pool)
        args = _combo_to_positional_named(combo, ctx)
        return await engine.execute(_keyword_execution_params(session_id, keyword, args))

    return await fallback.run_async(ctx.normalized_param_lists, attempt, f"keyword '{keyword}'")


async def _try_combos_positional(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    normalized_param_lists: List[List[str]],
    method: Callable[..., Any] | None = None,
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

    return await fallback.run_async(normalized_param_lists, attempt, f"keyword '{keyword}'")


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


async def _execute_keyword_with_fallback(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    params: List[str | List[str]] | Dict[str, str | List[str]],
    method: Callable[..., Any],
) -> Any:
    """Execute a keyword via ExecutionEngine, trying its params' fallback values as the CSV runner does."""
    if isinstance(params, dict):
        ctx = _build_named_param_context(method, params)
        if ctx.normalized_param_lists:
            return await _try_combos_named(engine, session_id, keyword, ctx)
        params = []
    fallback.check_arity(method, len(params), keyword)
    return await _try_combos_positional(engine, session_id, keyword, _build_positional_normalized(params), method)


_SESSION_MUTATION_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]] = (
    WeakKeyDictionary()
)
_SESSION_ACTION_LOCKS: WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]] = (
    WeakKeyDictionary()
)


def _loop_session_lock(
    registry: WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]],
    session_id: str,
) -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    per_loop = registry.setdefault(loop, {})
    return per_loop.setdefault(session_id, asyncio.Lock())


def _session_mutation_lock(session_id: str) -> asyncio.Lock:
    return _loop_session_lock(_SESSION_MUTATION_LOCKS, session_id)


def _session_action_lock(session_id: str) -> asyncio.Lock:
    return _loop_session_lock(_SESSION_ACTION_LOCKS, session_id)


async def _setup_request_template_overrides(
    session: Session, template_images: Optional[Dict[str, str]]
) -> List[str]:
    """Write template images to a temp dir and update session.request_template_overrides. Returns temp dirs for cleanup."""
    if not template_images:
        return []
    temp_dir = tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX)
    staged: Dict[str, str] = {}
    try:
        for name, b64_value in template_images.items():
            try:
                _safe_template_filename(name)
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e  # NOSONAR delete_session turns this into a 500
            try:
                raw = _decode_template_base64(b64_value)
            except (ValueError, OpticsError) as e:
                raise HTTPException(status_code=400, detail=f"{MSG_INVALID_BASE64_IMAGE} {e}") from e  # NOSONAR delete_session turns this into a 500
            path = os.path.join(temp_dir, f"{uuid.uuid4().hex}{TEMPLATE_EXT_PNG}")
            await asyncio.to_thread(_write_bytes_to_path, path, raw)
            staged[name] = path
        session.request_template_overrides.update(staged)
    except BaseException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    return [temp_dir]


def _cleanup_request_overrides(session: Session, request_temp_dirs: List[str]) -> None:
    session.request_template_overrides.clear()
    for dir_path in request_temp_dirs:
        try:
            shutil.rmtree(dir_path, ignore_errors=True)
        except OSError as e:
            internal_logger.warning(
                "Failed to remove request template directory %s: %s", dir_path, e
            )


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


def _get_session_with_logging(session_id: str) -> Optional[Session]:
    cached = getattr(session_manager, "_local_runtimes", getattr(session_manager, "sessions", {}))
    was_cached = session_id in cached
    try:
        session = session_manager.get_session(session_id)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    if session is not None and not was_cached and isinstance(getattr(session, "config", None), Config):
        reconfigure_logging(session.config)
    return session


def _sync_session_state(session_id: str) -> None:
    sync = getattr(session_manager, "sync_state", None)
    if sync is not None:
        sync(session_id)


def _renew_session_lease(session_id: str) -> None:
    store = getattr(session_manager, "store", None)
    if store is not None and not store.renew_lease(
        session_id, session_manager.instance_id, session_manager.lease_ttl
    ):
        raise SessionOwnedElsewhere(session_id)


async def _sync_after_keyword_success(
    session_id: str, execution_id: str, keyword: str
) -> None:
    try:
        await asyncio.to_thread(_sync_session_state, session_id)
    except Exception as sync_err:
        internal_logger.error(
            "Post-execution state sync failed after keyword '%s' in session %s: %s",
            keyword,
            session_id,
            sync_err,
        )
        status_code = sync_err.status_code if isinstance(sync_err, OpticsError) else 500
        raise HTTPException(
            status_code=status_code,
            detail={
                "status": "STATE_SYNC_FAILED",
                "executed": True,
                "execution_id": execution_id,
                "message": f"Keyword {keyword} executed, but session state sync failed: {plain(sync_err)}",
            },
        ) from sync_err


def _restore_session_state(session: Session, prev_state: Optional[SessionState]) -> None:
    if prev_state is None or not hasattr(session, "state"):
        return
    runtime_lock = getattr(getattr(session, "runtime", None), "lock", None)
    ctx = runtime_lock if runtime_lock is not None else nullcontext()
    with ctx:
        session.state = prev_state


async def _mutate_and_sync_session(
    session_id: str,
    session: Session,
    apply_fn: Callable[[], Any],
    rollback: Callable[[], None],
) -> None:
    prev_state = session.state.model_copy(deep=True) if isinstance(getattr(session, "state", None), SessionState) else None
    busy_started = False
    begin_busy = getattr(session, "begin_busy", None)
    end_busy = getattr(session, "end_busy", None)
    try:
        if begin_busy is not None:
            begin_busy()
            busy_started = True
        maybe_coro = apply_fn()
        if inspect.isawaitable(maybe_coro):
            await maybe_coro
        await asyncio.to_thread(_sync_session_state, session_id)
    except Exception as e:
        rollback()
        _restore_session_state(session, prev_state)
        if isinstance(e, OpticsError):
            raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
        raise HTTPException(status_code=500, detail=plain(e)) from e
    finally:
        if busy_started and end_busy is not None:
            end_busy()


async def _cleanup_after_keyword(
    session: Session,
    session_id: str,
    request_temp_dirs: List[str],
    *,
    busy_started: bool,
    keyword_succeeded: bool,
    state_synced: bool,
) -> None:
    _cleanup_request_overrides(session, request_temp_dirs)
    if not keyword_succeeded and not state_synced:
        try:
            await asyncio.to_thread(_sync_session_state, session_id)
        except Exception as sync_err:
            internal_logger.warning(
                "Best-effort state sync after failed keyword in %s failed: %s",
                session_id,
                sync_err,
            )
    if busy_started:
        end_busy = getattr(session, "end_busy", None)
        if end_busy is not None:
            end_busy()


async def _run_session_keyword(
    session: Session, session_id: str, execution_id: str, request: ExecuteRequest
) -> Any:
    engine = ExecutionEngine(session_manager)
    request_temp_dirs: List[str] = []
    busy_started = False
    keyword_succeeded = False
    state_synced = False
    result: Any = None

    async with _session_action_lock(session_id):
        try:
            begin_busy = getattr(session, "begin_busy", None)
            if begin_busy is not None:
                begin_busy()
                busy_started = True
            _renew_session_lease(session_id)
            request_temp_dirs = await _setup_request_template_overrides(session, request.template_images)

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
            keyword_succeeded = True

            await session.event_queue.put(ExecutionEvent(
                execution_id=execution_id,
                status=STATUS_SUCCESS,
                message=f"Keyword {request.keyword} executed successfully"
            ).model_dump())
            _cleanup_request_overrides(session, request_temp_dirs)
            request_temp_dirs.clear()
            await _sync_after_keyword_success(session_id, execution_id, request.keyword)
            state_synced = True
        except HTTPException:
            raise
        except Exception as e:
            await _handle_execution_failure(e, session, execution_id, request.keyword)
        finally:
            await _cleanup_after_keyword(
                session,
                session_id,
                request_temp_dirs,
                busy_started=busy_started,
                keyword_succeeded=keyword_succeeded,
                state_synced=state_synced,
            )
    return result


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
    Optional template_images: names to base64 image data for vision-based keywords.
    Returns execution status and result.
    """
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)

    if request.mode != MODE_KEYWORD or not request.keyword:
        raise HTTPException(status_code=400, detail=MSG_ONLY_KEYWORD_MODE_SUPPORTED)  # NOSONAR delete_session turns this into a 500
    if isinstance(session.elements, ElementData):
        use_secrets(session.elements.secrets)

    execution_id = str(uuid.uuid4())
    result = await _run_session_keyword(session, session_id, execution_id, request)
    return ExecutionResponse(
        execution_id=execution_id,
        status=STATUS_SUCCESS,
        data={KEY_RESULT: result} if not isinstance(result, dict) else result,
    )


@app.post(
    "/v1/sessions/{session_id}/templates",
    responses={
        400: {"description": "Invalid base64 image data or unsafe template name"},
        404: {"description": SESSION_NOT_FOUND},
        500: {"description": MSG_SYNC_FAILED_DESC},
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
    base_dir = session._session_dir
    os.makedirs(base_dir, exist_ok=True)
    try:
        _safe_template_filename(body.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    async with _session_mutation_lock(session_id):
        new_path = os.path.join(base_dir, f"{uuid.uuid4().hex}{TEMPLATE_EXT_PNG}")
        prev_path = session.inline_templates.get(body.name)

        async def _apply_upload() -> None:
            await asyncio.to_thread(_write_bytes_to_path, new_path, raw)
            session.inline_templates[body.name] = new_path

        def _rollback_upload() -> None:
            if prev_path is None:
                session.inline_templates.pop(body.name, None)
            else:
                session.inline_templates[body.name] = prev_path
            if os.path.exists(new_path):
                os.remove(new_path)

        await _mutate_and_sync_session(session_id, session, _apply_upload, _rollback_upload)
        if prev_path and prev_path != new_path and prev_path not in session.inline_templates.values():
            if os.path.dirname(prev_path) == base_dir and os.path.exists(prev_path):
                os.remove(prev_path)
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
        500: {"description": MSG_SYNC_FAILED_DESC},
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
    try:
        modules, elements = _read_session_modules(body.modules_csv, body.elements_csv)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e

    async with _session_mutation_lock(session_id):
        prev_modules = session.modules
        prev_elements = dict(session.elements.elements) if isinstance(session.elements, ElementData) else None

        def _apply_modules() -> None:
            session.modules = modules
            if isinstance(session.elements, ElementData):
                session.elements.elements.update(elements.elements)

        def _rollback_modules() -> None:
            session.modules = prev_modules
            if prev_elements is not None and isinstance(session.elements, ElementData):
                session.elements.elements = prev_elements

        await _mutate_and_sync_session(session_id, session, _apply_modules, _rollback_modules)
    return {"modules": len(modules.modules) if modules else 0, "elements": len(elements.elements)}


@app.put(
    "/v1/sessions/{session_id}/popup_rules",
    responses={
        400: {"description": "A rule list that cannot be read (E0501)"},
        404: {"description": SESSION_NOT_FOUND},
        500: {"description": MSG_SYNC_FAILED_DESC},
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
        new_rules = parse_popup_rules(body.popup_rules)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e

    async with _session_mutation_lock(session_id):
        prev_rules = list(session.config.popup_rules)

        def _apply_rules() -> None:
            session.config.popup_rules = new_rules

        def _rollback_rules() -> None:
            session.config.popup_rules = prev_rules

        await _mutate_and_sync_session(session_id, session, _apply_rules, _rollback_rules)
    return {"popup_rules": len(new_rules)}


@app.put(
    "/v1/sessions/{session_id}/appium_settings",
    responses={
        400: {"description": "The session's driver cannot change Appium settings"},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": MSG_SESSION_OWNED_ELSEWHERE},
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
    driver = session.driver.active_instance if session.driver else None
    update = getattr(driver, "update_appium_settings", None)
    if update is None:
        raise HTTPException(status_code=400, detail="The session's driver cannot change Appium settings.")
    busy_started = False
    begin_busy = getattr(session, "begin_busy", None)
    end_busy = getattr(session, "end_busy", None)
    async with _session_action_lock(session_id):
        try:
            if begin_busy is not None:
                begin_busy()
                busy_started = True
            _renew_session_lease(session_id)
            await asyncio.to_thread(update, body.settings)
        except OpticsError as e:
            raise HTTPException(status_code=e.status_code, detail=plain(e)) from e
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Could not change the Appium settings: {e}") from e
        finally:
            if busy_started and end_busy is not None:
                end_busy()
    return {"settings": sorted(body.settings)}


@app.post(
    "/v1/sessions/{session_id}/api",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={
        400: {"description": "Invalid API data format"},
        404: {"description": SESSION_NOT_FOUND},
        500: {"description": MSG_SYNC_FAILED_DESC},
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

    async with _session_mutation_lock(session_id):
        prev_apis = session.apis

        def _apply_apis() -> None:
            session.apis = api_data

        def _rollback_apis() -> None:
            session.apis = prev_apis

        await _mutate_and_sync_session(session_id, session, _apply_apis, _rollback_apis)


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
    session = _caller_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    elements = session.elements
    return {"variables": elements.elements if isinstance(elements, ElementData) else {}}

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
    session = _caller_session(session_id)
    if not session:
        internal_logger.error(f"Session not found for event streaming: {session_id}")
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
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

def _adjust_active_streams(session: Session, delta: int) -> None:
    adjust = getattr(session, "adjust_active_streams", None)
    if adjust is not None:
        adjust(delta)
        return
    if hasattr(session, "active_streams"):
        session.active_streams = max(0, session.active_streams + delta)


def _active_stream_session(session_id: str) -> Optional[Session]:
    cached = getattr(session_manager, "_local_runtimes", getattr(session_manager, "sessions", {}))
    if session_id not in cached:
        store = getattr(session_manager, "store", None)
        if store is not None:
            stored = store.get_state(session_id)
            if stored is None or stored.status in (SessionStatus.DETACHED, SessionStatus.TERMINATED):
                return None
    try:
        session = _get_session_with_logging(session_id)
    except HTTPException:
        return None
    if session is not None and getattr(getattr(session, "state", None), "status", None) == SessionStatus.DETACHED:
        return None
    return session


def _swap_tracked_session(tracked: Session, current: Session) -> Session:
    if current is not tracked:
        _adjust_active_streams(current, 1)
        _adjust_active_streams(tracked, -1)
    return current


def _persist_workspace_hash_if_current(
    session_id: str,
    expected_session: Session,
    workspace_data: Dict[str, Any],
    last_sent_hash: Optional[str],
) -> tuple[bool, bool, str]:
    cached = getattr(session_manager, "_local_runtimes", getattr(session_manager, "sessions", {}))
    runtime_lock = getattr(getattr(expected_session, "runtime", None), "lock", None)
    ctx = runtime_lock if runtime_lock is not None else nullcontext()
    with ctx:
        if cached.get(session_id) is not expected_session:
            return False, False, ""
        if getattr(getattr(expected_session, "state", None), "status", None) != SessionStatus.ACTIVE:
            return False, False, ""
        current_hash = _compute_workspace_hash(workspace_data)
        if expected_session.state.metadata.get("workspace_hash") != current_hash:
            expected_session.state.metadata["workspace_hash"] = current_hash
            store = getattr(session_manager, "store", None)
            if store is not None:
                _renew_session_lease(session_id)
                store.save_state(expected_session.state)
        should_emit = last_sent_hash is None or current_hash != last_sent_hash
        return True, should_emit, current_hash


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
    last_sent_hash: Optional[str] = None
    session_id = session.session_id
    tracked_session = session
    _adjust_active_streams(tracked_session, 1)

    try:
        while True:
            try:
                current_session = _active_stream_session(session_id)
                if not current_session:
                    internal_logger.warning(f"Session {session_id} no longer exists, ending workspace stream")
                    break
                tracked_session = _swap_tracked_session(tracked_session, current_session)

                workspace_data = await _gather_workspace_data(current_session, include_source, filter_config)
                still_current, should_emit, next_hash = _persist_workspace_hash_if_current(
                    session_id, current_session, workspace_data, last_sent_hash
                )
                if not still_current:
                    break
                if should_emit:
                    last_sent_hash = next_hash
                    internal_logger.debug(f"Workspace data changed for session {session_id}, emitting update")
                    yield {KEY_DATA: json.dumps(workspace_data)}
                    last_heartbeat = asyncio.get_event_loop().time()
                else:
                    now = asyncio.get_event_loop().time()
                    if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                        internal_logger.debug(f"Heartbeat for workspace stream session {session_id}")
                        yield {KEY_DATA: json.dumps({KEY_TYPE: WORKSPACE_TYPE_HEARTBEAT, KEY_TIMESTAMP: now})}
                        last_heartbeat = now

                await asyncio.sleep(interval_seconds)

            except asyncio.CancelledError:
                internal_logger.warning(f"Workspace stream cancelled for session {session_id}")
                raise
            except Exception as e:
                internal_logger.error(f"Error in workspace stream for session {session_id}: {e}")
                yield {KEY_DATA: json.dumps({
                    KEY_TYPE: WORKSPACE_TYPE_ERROR,
                    KEY_MESSAGE: plain(e),
                    KEY_SCREENSHOT: "",
                    KEY_ELEMENTS: [],
                    KEY_SCREENSHOT_FAILED: True
                })}
                await asyncio.sleep(interval_seconds)
    finally:
        _adjust_active_streams(tracked_session, -1)


async def _poll_session_event(current_session: Session, poll_timeout: float) -> tuple[bool, Any]:
    try:
        async with asyncio.timeout(poll_timeout):
            return True, await current_session.event_queue.get()
    except asyncio.TimeoutError:
        return False, None


def _event_payload(status_val: str, message: str, execution_id: str = EXECUTION_ID_UNKNOWN) -> Dict[str, str]:
    return {
        KEY_DATA: json.dumps(
            ExecutionEvent(
                execution_id=execution_id,
                status=status_val,
                message=message,
            ).model_dump()
        )
    }


async def _step_event_stream(
    session_id: str, current_session: Session, poll_timeout: float
) -> tuple[Optional[Dict[str, str]], bool]:
    received, event = await _poll_session_event(current_session, poll_timeout)
    if received:
        if event is None:
            return None, True
        internal_logger.debug(f"Streaming event for session {session_id}: {event}")
        return {KEY_DATA: json.dumps(event)}, False
    if not _active_stream_session(session_id):
        return None, True
    internal_logger.debug(f"Heartbeat for session {session_id}")
    return _event_payload(STATUS_HEARTBEAT, "No new event, sending heartbeat", EXECUTION_ID_HEARTBEAT), False


def _set_stream_event_loop(session: Session) -> None:
    runtime = getattr(session, "runtime", None)
    if runtime is not None:
        runtime.event_loop = asyncio.get_running_loop()


async def event_generator(session: Session):
    """
    Generator for streaming execution events and heartbeats for a session.
    Yields events as SSE data.
    """
    HEARTBEAT_INTERVAL = 15  # seconds
    session_id = session.session_id
    tracked_session = session
    _set_stream_event_loop(tracked_session)
    _adjust_active_streams(tracked_session, 1)

    try:
        while True:
            try:
                current_session = _active_stream_session(session_id)
                if not current_session:
                    break
                tracked_session = _swap_tracked_session(tracked_session, current_session)
                _set_stream_event_loop(current_session)
                payload, stop = await _step_event_stream(
                    session_id, current_session, HEARTBEAT_INTERVAL
                )
                if stop:
                    break
                if payload is not None:
                    yield payload
            except AttributeError as attr_err:
                internal_logger.error(f"AttributeError in event streaming for session {session_id}: {attr_err}")
                yield _event_payload(STATUS_ERROR, f"AttributeError: {attr_err}")
                break
            except asyncio.CancelledError as cancel_err:
                internal_logger.warning(f"Event streaming cancelled for session {session_id}: {cancel_err}")
                yield _event_payload(STATUS_CANCELLED, f"Event streaming cancelled: {cancel_err}")
                raise
            except Exception as e:
                internal_logger.error(f"General error in event streaming for session {session_id}: {e}")
                yield _event_payload(STATUS_ERROR, f"Event streaming failed: {e}")
                break
    finally:
        _adjust_active_streams(tracked_session, -1)


def _find_session_for_stop(session_id: str) -> tuple[bool, Optional[Session]]:
    cached = getattr(session_manager, "_local_runtimes", None)
    store = getattr(session_manager, "store", None)
    if cached is None and store is None:
        session = _get_session_with_logging(session_id)
        return (session is not None), session
    local = (cached or {}).get(session_id)
    if local is not None:
        return True, local
    state = store.get_state(session_id) if store is not None else None
    if state is None or state.status == SessionStatus.TERMINATED:
        return False, None
    return True, None


@app.delete(
    "/v1/sessions/{session_id}/stop",
    response_model=TerminationResponse,
    responses={
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": MSG_SESSION_OWNED_ELSEWHERE},
        503: {"description": "Backend session could not be terminated; retry later"},
    },
)
async def delete_session(session_id: str):
    """
    Close the session's app, then terminate the session and clean up its resources,
    even when the app does not close.
    """
    if not _caller_owns_session(session_id):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    exists, local_session = _find_session_for_stop(session_id)
    if not exists:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    local_state = getattr(local_session, "state", None) if local_session is not None else None
    if isinstance(local_state, SessionState) and not _caller_owns_session(session_id, local_state):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    if local_session is not None:
        kill_request = ExecuteRequest(
            mode=MODE_KEYWORD,
            keyword=KEYWORD_CLOSE_AND_TERMINATE_APP,
            params=[],
        )
        try:
            await execute_keyword(session_id, kill_request)
        except Exception as e:
            internal_logger.warning(f"Could not close the app of session {session_id}; terminating it anyway: {e}")
    try:
        await asyncio.to_thread(session_manager.terminate_session, session_id)
    except SessionOwnedElsewhere as e:
        raise HTTPException(status_code=409, detail=e.to_payload(include_status=True)) from e
    except OpticsError as e:
        raise HTTPException(
            status_code=503,
            detail={"code": e.code.value, "status": 503, "message": plain(e)},
        ) from e
    except Exception as e:
        raise HTTPException(
            status_code=503,
            detail=f"Failed to terminate session {session_id}: {plain(e)}",
        ) from e
    with _owners_lock:
        _session_owners.pop(session_id, None)
    internal_logger.info(f"Terminated session: {session_id}")
    return TerminationResponse()


def _url_has_credentials(value: Any) -> bool:
    if not isinstance(value, str) or "://" not in value:
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return True
    if parts.username is not None or parts.password is not None:
        return True
    return any(bool(v) and is_secret_entry(k, v) for k, v in parse_qsl(parts.query))


def _tree_has_marked_secret(node: Any) -> bool:
    if isinstance(node, str):
        return node.startswith(SENSITIVE_PREFIX)
    if isinstance(node, dict):
        return any(_tree_has_marked_secret(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_tree_has_marked_secret(item) for item in node)
    return False


def _dict_has_credentials(node: Any) -> bool:
    if isinstance(node, str):
        return node.startswith(SENSITIVE_PREFIX)
    if isinstance(node, dict):
        if isinstance(node.get("headers"), dict) and node["headers"]:
            return True
        if node.get("storage_state") is not None:
            return True
        return any(
            (bool(v) and (is_secret_entry(str(k), v) or (k in ("url", "endpoint") and _url_has_credentials(v))))
            or _dict_has_credentials(v)
            for k, v in node.items()
        )
    if isinstance(node, list):
        return any(_dict_has_credentials(item) for item in node)
    return False


def _snapshot_has_credentials(state: SessionState) -> bool:
    if state.elements and state.elements.secrets:
        return True
    apis_dump = state.apis.model_dump() if state.apis else None
    modules_dump = state.modules.model_dump() if state.modules else None
    test_cases_dump = state.test_cases.model_dump() if state.test_cases else None
    elements_dump = state.elements.model_dump() if state.elements else None
    return (
        _dict_has_credentials(state.config)
        or _dict_has_credentials(state.driver_binding.model_dump())
        or _dict_has_credentials(apis_dump)
        or _tree_has_marked_secret(modules_dump)
        or _tree_has_marked_secret(test_cases_dump)
        or _tree_has_marked_secret(elements_dump)
    )


def _has_api_token_auth() -> bool:
    return bool(api_token() or api_callers())


def _require_token_for_credentials(state: SessionState) -> None:
    if not _has_api_token_auth() and _snapshot_has_credentials(state):
        raise HTTPException(
            status_code=401,
            detail="Exporting or migrating a session with credentials requires OPTICS_API_TOKEN or OPTICS_API_TOKENS",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _require_caller_session_access(session_id: str, state: Optional[SessionState] = None) -> None:
    if not _caller_owns_session(session_id, state):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)


@app.post(
    "/v1/sessions/{session_id}/export",
    response_model=SessionState,
    responses={
        400: {"description": "Session state could not be exported"},
        401: {"description": "OPTICS_API_TOKEN or OPTICS_API_TOKENS required for credential-bearing export"},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": MSG_SESSION_OWNED_ELSEWHERE},
    },
)
async def export_session(session_id: str):
    """Export a portable, serializable SessionState snapshot for the session."""
    if _REST_REQUEST.get():
        caller = current_caller()
        with _owners_lock:
            has_local_owner = session_id in _session_owners
            local_owner = _session_owners.get(session_id)
        if has_local_owner and local_owner != caller:
            raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    try:
        exported = await asyncio.to_thread(session_manager.export_state, session_id)
    except SessionOwnedElsewhere as e:
        raise HTTPException(status_code=409, detail=plain(e)) from e
    except OpticsError as e:
        status_code = 404 if e.code == Code.E0601 else 400
        raise HTTPException(status_code=status_code, detail=plain(e)) from e
    _require_caller_session_access(session_id, exported)
    _require_token_for_credentials(exported)
    return exported


_DEFAULT_APPIUM_URL = "http://127.0.0.1:4723"


def _placement_from_details(
    idx: int, name: str, details: Any
) -> Optional[Tuple[int, str, Optional[str]]]:
    if isinstance(details, DependencyConfig):
        enabled, url = details.enabled, details.url
    elif isinstance(details, dict):
        enabled, url = details.get(KEY_ENABLED, True), details.get(KEY_URL)
    else:
        return None
    if not enabled:
        return None
    return (idx, name, url or (_DEFAULT_APPIUM_URL if name == SOURCE_APPIUM else None))


def _authorized_driver_placements(
    driver_sources: List[Dict[str, Any]],
) -> List[Tuple[int, str, Optional[str]]]:
    placements: List[Tuple[int, str, Optional[str]]] = []
    enabled_idx = 0
    for entry in driver_sources:
        for name, details in entry.items():
            placement = _placement_from_details(enabled_idx, name, details)
            if placement is not None:
                placements.append(placement)
                enabled_idx += 1
    return placements


def _authorized_urls_for(
    placements: List[Tuple[int, str, Optional[str]]],
    driver_name: Optional[str],
    idx: Optional[int],
) -> set[str]:
    urls: set[str] = set()
    for p_idx, p_name, p_url in placements:
        if not p_url:
            continue
        if idx is not None and p_idx != idx:
            continue
        if driver_name and p_name != driver_name:
            continue
        urls.add(str(p_url).strip().rstrip("/"))
    return urls


def _validate_reattach_entry(
    driver_name: Optional[str],
    endpoint: Optional[str],
    capabilities: Any,
    placements: List[Tuple[int, str, Optional[str]]],
    idx: Optional[int] = None,
) -> None:
    caps = capabilities if isinstance(capabilities, dict) else {}
    effective_name = driver_name or SOURCE_APPIUM
    _refuse_server_side_reads(effective_name, endpoint, caps, enabled=True)
    if endpoint:
        normalized = str(endpoint).strip().rstrip("/")
        authorized = _authorized_urls_for(placements, driver_name, idx)
        if not authorized or normalized not in authorized:
            raise OpticsError(
                Code.E0501,
                f"{effective_name}: attachment endpoint is not authorized by driver_sources",
            )


def _validate_drivers_list_reattach(
    drivers_list: Any, placements: List[Tuple[int, str, Optional[str]]]
) -> None:
    if drivers_list is None:
        return
    if not isinstance(drivers_list, list):
        raise OpticsError(Code.E0503, "Malformed '__drivers__' list in driver_binding.reattach_params.")
    for item in drivers_list:
        if not isinstance(item, dict):
            raise OpticsError(Code.E0503, "Each '__drivers__' entry must be a mapping.")
        raw_sub = item.get("reattach_params")
        if raw_sub is not None and not isinstance(raw_sub, dict):
            raise OpticsError(Code.E0503, "Each '__drivers__' entry's 'reattach_params' must be a mapping.")
        sub_params = raw_sub if isinstance(raw_sub, dict) else {}
        sub_endpoint = sub_params.get("endpoint") or sub_params.get("url") or item.get("endpoint")
        _validate_reattach_entry(
            item.get("driver_name"),
            sub_endpoint,
            sub_params.get("capabilities"),
            placements,
            idx=item.get("index"),
        )


def _validate_keyed_reattach(
    params: Dict[str, Any], placements: List[Tuple[int, str, Optional[str]]]
) -> None:
    for key, val in params.items():
        if key in ("capabilities", "__drivers__") or not isinstance(val, dict):
            continue
        sub_idx = int(key) if key.isdigit() else None
        sub_name = None if key.isdigit() else key
        sub_endpoint = val.get("endpoint") or val.get("url")
        _validate_reattach_entry(sub_name, sub_endpoint, val.get("capabilities"), placements, idx=sub_idx)


def _validate_reattach_binding(
    driver_binding: Any, driver_sources: List[Dict[str, Any]]
) -> None:
    placements = _authorized_driver_placements(driver_sources)
    params = driver_binding.reattach_params if isinstance(driver_binding.reattach_params, dict) else {}
    top_endpoint = params.get("endpoint") or params.get("url") or driver_binding.endpoint
    if top_endpoint or params.get("capabilities"):
        _validate_reattach_entry(
            driver_binding.driver_name, top_endpoint, params.get("capabilities"), placements
        )
    _validate_drivers_list_reattach(params.get("__drivers__"), placements)
    _validate_keyed_reattach(params, placements)


def _validate_source_entries(source_list: List[Dict[str, Any]]) -> None:
    for entry in source_list:
        for name, details in entry.items():
            if isinstance(details, DependencyConfig):
                url = details.url
                capabilities = details.capabilities
                enabled = details.enabled
            elif isinstance(details, dict):
                url = details.get(KEY_URL)
                capabilities = details.get(KEY_CAPABILITIES) or {}
                enabled = details.get(KEY_ENABLED, True)
            else:
                url = None
                capabilities = {}
                enabled = True
            _refuse_server_side_reads(name, url, capabilities, enabled)


def _validate_imported_state(state: SessionState) -> SessionState:
    validated = state.model_copy(deep=True)
    cfg = config_from(validated.config)
    if not server_reads_allowed:
        if cfg.project_path:
            raise OpticsError(
                Code.E0501,
                "project_path names a server folder; upload templates with POST /v1/sessions/{session_id}/templates instead",
            )
        if validated.templates and validated.templates.templates:
            raise OpticsError(
                Code.E0501,
                "templates with server paths are not allowed for remote callers; upload templates with POST /v1/sessions/{session_id}/templates instead",
            )
        cfg.save_captures = False
        cfg.event_attributes_json = None
        cfg.json_path = None
        cfg.log_path = None
        cfg.execution_output_path = None
    cfg.remote_caller = not server_reads_allowed
    for source_list in (
        cfg.driver_sources,
        cfg.elements_sources,
        cfg.text_detection,
        cfg.image_detection,
        cfg.llm_models,
    ):
        _validate_source_entries(source_list)
    _validate_reattach_binding(validated.driver_binding, cfg.driver_sources)
    validated.config = cfg.model_dump()
    return validated


def _check_import_caller_ownership(session_id: str, caller: Optional[str]) -> bool:
    with _owners_lock:
        has_local_owner = session_id in _session_owners
        local_owner = _session_owners.get(session_id)
    if has_local_owner and local_owner != caller:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    store = getattr(session_manager, "store", None)
    existing_store = store.get_state(session_id) if store is not None else None
    store_owner = existing_store.metadata.get("owner_caller") if existing_store is not None else None
    if store_owner is not None and store_owner != caller:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    if caller is not None and existing_store is not None and store_owner is None and not has_local_owner:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    return has_local_owner


def _reserve_import_slot(session_id: str, caller: Optional[str], already_owned: bool) -> bool:
    cached = getattr(session_manager, "_local_runtimes", None)
    if already_owned and (cached is None or session_id in cached):
        return False
    try:
        refused = _reserve_session(caller)
    except OpticsError as e:
        internal_logger.error("Refusing a session import: %s", e)
        raise HTTPException(status_code=500, detail=MSG_SESSION_LIMIT_MISCONFIGURED) from e
    if refused:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=refused)
    return True


def _prepare_import_for_caller(state: SessionState) -> tuple[SessionState, Optional[str], bool]:
    caller = current_caller()
    is_rest = _REST_REQUEST.get()
    already_owned = _check_import_caller_ownership(state.session_id, caller) if is_rest else False
    validated_state = _validate_imported_state(state)
    if not is_rest:
        return validated_state, caller, False
    if caller is not None:
        validated_state.metadata["owner_caller"] = caller
    else:
        validated_state.metadata.pop("owner_caller", None)
    return validated_state, caller, _reserve_import_slot(state.session_id, caller, already_owned)


def _session_driver_id(session: Optional[Session]) -> Optional[str]:
    if not session or session.driver is None:
        return None
    try:
        return session.driver.get_driver_session_id()
    except Exception:
        return None


async def _create_imported_runtime(validated_state: SessionState, caller: Optional[str], needs_slot: bool) -> str:
    creating = asyncio.ensure_future(asyncio.to_thread(session_manager.create_session_from_state, validated_state))
    try:
        session_id = await asyncio.shield(creating)
    except BaseException:
        if needs_slot:
            await asyncio.shield(asyncio.ensure_future(_abandon_start(creating, caller)))
        raise
    if needs_slot:
        _settle_session(caller, session_id)
    return session_id


@app.post(
    "/v1/sessions/import",
    response_model=SessionResponse,
    responses={
        400: {"description": "Invalid session state or strict reattachment failed"},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": "Session ID is currently owned by another instance"},
        429: {"description": "The caller already runs the sessions OPTICS_MAX_SESSIONS_PER_CALLER allows"},
        500: {"description": MSG_SESSION_LIMIT_MISCONFIGURED},
    },
)
async def import_session(state: SessionState):
    """Import a SessionState snapshot and reconstruct its runtime on this instance."""
    try:
        validated_state, caller, needs_slot = _prepare_import_for_caller(state)
        session_id = await _create_imported_runtime(validated_state, caller, needs_slot)
        session = session_manager.get_session(session_id)
        if session is not None:
            reconfigure_logging(session.config)
        return SessionResponse(
            session_id=session_id,
            driver_id=_session_driver_id(session),
            status=STATUS_CREATED,
        )
    except HTTPException:
        raise
    except SessionOwnedElsewhere as e:
        raise HTTPException(status_code=409, detail=plain(e)) from e
    except OpticsError as e:
        raise HTTPException(status_code=400, detail=plain(e)) from e


@app.post(
    "/v1/sessions/{session_id}/migrate",
    response_model=SessionState,
    responses={
        400: {"description": "Session does not support live migration"},
        401: {"description": "OPTICS_API_TOKEN or OPTICS_API_TOKENS required for credential-bearing migration"},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": "Session is busy or owned by another instance"},
    },
)
async def migrate_session(session_id: str):
    """Detach a migratable session from this instance so another instance can rehydrate it."""
    if _REST_REQUEST.get():
        caller = current_caller()
        with _owners_lock:
            has_local_owner = session_id in _session_owners
            local_owner = _session_owners.get(session_id)
        if has_local_owner and local_owner != caller:
            raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    try:
        async with _session_mutation_lock(session_id):
            current = await asyncio.to_thread(session_manager.export_state, session_id)
            _require_caller_session_access(session_id, current)
            _require_token_for_credentials(current)
            return await asyncio.to_thread(session_manager.migrate_session, session_id)
    except SessionOwnedElsewhere as e:
        raise HTTPException(status_code=409, detail=plain(e)) from e
    except OpticsError as e:
        if e.code == Code.E0105:
            raise HTTPException(status_code=400, detail=plain(e)) from e
        if "busy" in plain(e).lower():
            raise HTTPException(status_code=409, detail=plain(e)) from e
        raise HTTPException(status_code=404, detail=plain(e)) from e
