import asyncio
import base64
import csv
import hashlib
import hmac
import inspect
import io
import json
import os
import secrets
import shutil
import tempfile
import threading
import uuid
import warnings
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Annotated, Literal, Optional, Dict, Any, List, cast, Callable, Tuple, NamedTuple
from urllib.parse import urlsplit
from fastapi import FastAPI, HTTPException, Header, Query, Body
from fastapi import status
from pydantic import BaseModel, ValidationError
from sse_starlette.sse import EventSourceResponse
from optics_framework.common.session_manager import (
    MAX_INLINE_TEMPLATE_BYTES,
    Session,
    SessionConflictError,
    SessionManager,
    create_session_store,
    reregister_element_secrets,
    safe_template_filename,
)
from optics_framework.common.models import ApiData, DriverBinding, ElementData, ModuleData, SessionState, parse_popup_rules
from optics_framework.common.execution import (
    ExecutionEngine,
    ExecutionParams,
)
from optics_framework.common.logging_config import (
    MIN_SECRET_LENGTH,
    internal_logger,
    is_secret_name,
    mask_secret_values,
    mask_secrets,
    reconfigure_logging,
    redact_secret_values,
    use_secrets,
)
from optics_framework.common.http_guard import add_http_guards, api_token, current_caller
from optics_framework.common.image_decode import image_size
from optics_framework.common import fallback
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.config_handler import Config, DependencyConfig, env_names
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

session_manager = SessionManager(store=create_session_store())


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
    session_token: Optional[str] = None


class SessionMigrationResponse(BaseModel):
    """Response model for detaching/migrating a session off the current server instance."""

    session_id: str
    status: str
    driver_binding: Optional[DriverBinding] = None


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


_CALLER_OWNER_META_KEY = "_caller_owner"


def _caller_allowed_for_state(session_id: str, state: Optional[SessionState]) -> bool:
    """Return True unless REST caller isolation hides this session from the current caller."""
    if not _REST_REQUEST.get():
        return True
    caller = current_caller()
    with _owners_lock:
        if session_id in _session_owners:
            return _session_owners[session_id] == caller
    if state is not None and _CALLER_OWNER_META_KEY in state.metadata:
        return state.metadata.get(_CALLER_OWNER_META_KEY) == caller
    return caller is None


def _caller_allowed_for_session(session_id: str, session: Optional[Session]) -> bool:
    return _caller_allowed_for_state(session_id, getattr(session, "state", None))


def _record_caller_owner(session_id: str, session: Optional[Session], caller: Optional[str]) -> None:
    if not _REST_REQUEST.get():
        return
    state = getattr(session, "state", None)
    if state is not None:
        state.metadata[_CALLER_OWNER_META_KEY] = caller
    with _owners_lock:
        _session_owners[session_id] = caller


def _drop_caller_owner(session_id: str) -> None:
    with _owners_lock:
        _session_owners.pop(session_id, None)


def _reserve_session(caller: Optional[str]) -> Optional[str]:
    """Count a session the caller is starting; when the caller already runs its limit, count nothing and say why."""
    if not _REST_REQUEST.get():
        return None
    limit = _max_sessions_per_caller()
    with _owners_lock:
        for ended in [sid for sid in _session_owners if session_manager.get_session(sid) is None]:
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
            await asyncio.to_thread(session_manager.terminate_session, late)
    finally:
        _settle_session(caller, None)


async def _end_after(launch: Optional[asyncio.Future], session_id: str) -> None:
    """End the session when its launch is over: a launch that a cancelled request left running opens the driver late."""
    if launch:
        await asyncio.gather(launch, return_exceptions=True)
    await asyncio.to_thread(session_manager.terminate_session, session_id)
    _drop_caller_owner(session_id)


async def _require_session(session_id: str) -> Session:
    """Return a local or rehydrated session, mapping missing, cross-caller, or conflicted ownership."""
    if not _caller_allowed_for_state(session_id, None):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    try:
        session = await asyncio.to_thread(session_manager.get_or_rehydrate, session_id)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    if not session or not _caller_allowed_for_session(session_id, session):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    if _REST_REQUEST.get():
        state = getattr(session, "state", None)
        owner = state.metadata.get(_CALLER_OWNER_META_KEY, current_caller()) if state is not None else current_caller()
        with _owners_lock:
            _session_owners.setdefault(session_id, owner)
    return session


def _invoke_sync_state(
    sync: Callable[..., Any],
    session_id: str,
    include_templates: bool,
    expected_session: Optional[Session],
) -> Any:
    try:
        return sync(session_id, include_templates=include_templates, expected_session=expected_session)
    except TypeError:
        return sync(session_id, include_templates=include_templates)


async def _sync_session_state(
    session_id: str,
    *,
    include_templates: bool = False,
    expected_session: Optional[Session] = None,
) -> Any:
    """Persist mutable session updates to the store when the session is managed locally."""
    sync = getattr(session_manager, "sync_state", None)
    if callable(sync):
        return await asyncio.to_thread(_invoke_sync_state, sync, session_id, include_templates, expected_session)
    return None


def _invoke_busy_op(fn: Callable[..., Any], session_id: str, session: Optional[Session]) -> None:
    try:
        fn(session_id, session)
    except TypeError:
        fn(session_id)


async def _wait_for_settled_task(task: "asyncio.Future[Any]") -> None:
    if task.done():
        return
    try:
        await asyncio.shield(task)
    except Exception:
        # Callers inspect task.exception() before choosing rollback vs keeping committed state.
        return


async def _await_shielded(coro_or_future: Any) -> Any:
    """Await ``coro_or_future`` while shielding worker execution across cancellation."""
    task = asyncio.ensure_future(coro_or_future)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await _wait_for_settled_task(task)
        raise


async def _acquire_busy(session_id: str, session: Optional[Session] = None) -> None:
    acquire = getattr(session_manager, "acquire_busy", None)
    if not callable(acquire):
        return
    task = asyncio.ensure_future(asyncio.to_thread(_invoke_busy_op, acquire, session_id, session))
    try:
        await _await_shielded(task)
    except asyncio.CancelledError:
        if task.done() and not task.cancelled() and task.exception() is None:
            await _release_busy(session_id, session)
        raise


async def _release_busy(session_id: str, session: Optional[Session] = None) -> None:
    release = getattr(session_manager, "release_busy", None)
    if not callable(release):
        return
    await _await_shielded(asyncio.to_thread(_invoke_busy_op, release, session_id, session))


_OWNER_TOKEN_META_KEY = "_owner_token_hash"  # nosec B105 - metadata key name, not a secret
_REDACTED_MARKER = "****"


def _issue_session_token(session: Session) -> str:
    """Mint a session-scoped secret token and store only its SHA-256 digest in session metadata."""
    token = secrets.token_urlsafe(24)
    session.state.metadata[_OWNER_TOKEN_META_KEY] = hashlib.sha256(token.encode()).hexdigest()
    return token


def _caller_authorized_for_secrets(session_token: Optional[str], state: SessionState) -> bool:
    """Return True when the caller authenticated via OPTICS_API_TOKEN or the session's owner token."""
    if api_token():
        return True
    expected = state.metadata.get(_OWNER_TOKEN_META_KEY)
    if not session_token or not isinstance(expected, str):
        return False
    presented = hashlib.sha256(session_token.encode()).hexdigest()
    return hmac.compare_digest(presented, expected)


def _redact_url_for_export(url: str) -> str:
    """Strip userinfo, path, and query tokens from URLs on unauthenticated export."""
    masked = mask_secrets(url)
    try:
        parts = urlsplit(masked)
    except ValueError:
        return _REDACTED_MARKER
    if parts.scheme and parts.hostname:
        return redact_url(masked)
    path_only = parts.path
    if parts.query:
        keys = [part.split("=", 1)[0] for part in parts.query.split("&") if part]
        redacted_query = "&".join(f"{k}={_REDACTED_MARKER}" for k in keys)
        return f"{path_only}?{redacted_query}"
    return path_only


def _redact_capabilities(caps: Dict[str, Any]) -> Dict[str, Any]:
    redacted = redact_secret_values(caps)
    headers = redacted.get("headers")
    if isinstance(headers, dict):
        redacted["headers"] = dict.fromkeys(headers, _REDACTED_MARKER)
    if "storage_state" in redacted:
        redacted["storage_state"] = _REDACTED_MARKER
    return mask_secret_values(redacted)


def _redact_driver_binding(binding: DriverBinding) -> DriverBinding:
    copied = binding.model_copy(deep=True)
    if copied.endpoint:
        copied.endpoint = _redact_url_for_export(copied.endpoint)
    if copied.reattach_handle:
        copied.reattach_handle = _REDACTED_MARKER
    copied.capabilities = _redact_capabilities(copied.capabilities)
    return copied


def _redact_source_cfg(cfg: Any) -> Any:
    if not isinstance(cfg, dict):
        return cfg
    cfg_copy = redact_secret_values(cfg)
    if isinstance(cfg_copy.get(KEY_URL), str):
        cfg_copy[KEY_URL] = _redact_url_for_export(cfg_copy[KEY_URL])
    if isinstance(cfg_copy.get(KEY_CAPABILITIES), dict):
        cfg_copy[KEY_CAPABILITIES] = _redact_capabilities(cfg_copy[KEY_CAPABILITIES])
    return cfg_copy


def _redact_source_list(entries: Any) -> Any:
    if not isinstance(entries, list):
        return entries
    return [
        {name: _redact_source_cfg(cfg) for name, cfg in entry.items()} if isinstance(entry, dict) else entry
        for entry in entries
    ]


def _redact_api_definition_request(definition: Any) -> None:
    if isinstance(getattr(definition, "endpoint", None), str):
        definition.endpoint = _redact_url_for_export(definition.endpoint)
    req = getattr(definition, "request", None)
    if req is None:
        return
    if isinstance(getattr(req, "headers", None), dict):
        req.headers = dict.fromkeys(req.headers, _REDACTED_MARKER)
    if getattr(req, "body", None) is not None:
        req.body = mask_secret_values(redact_secret_values(req.body))


def _redact_api_data(apis: Any) -> None:
    if hasattr(apis, "global_defaults") and isinstance(apis.global_defaults, dict):
        apis.global_defaults = _redact_capabilities(apis.global_defaults)
    collections = getattr(apis, "collections", None)
    if not isinstance(collections, dict):
        return
    for collection in collections.values():
        if isinstance(getattr(collection, "base_url", None), str):
            collection.base_url = _redact_url_for_export(collection.base_url)
        if isinstance(getattr(collection, "global_headers", None), dict):
            collection.global_headers = dict.fromkeys(collection.global_headers, _REDACTED_MARKER)
        for definition in getattr(collection, "apis", {}).values():
            _redact_api_definition_request(definition)


def _mask_with_known_tokens(value: Any, known_tokens: Any) -> Any:
    if isinstance(value, str):
        return "@:****" if value.startswith("@:") else mask_secrets(value, extra=known_tokens)
    if isinstance(value, dict):
        return {k: _mask_with_known_tokens(v, known_tokens) for k, v in value.items()}
    if isinstance(value, list):
        return [_mask_with_known_tokens(item, known_tokens) for item in value]
    if isinstance(value, tuple):
        return tuple(_mask_with_known_tokens(item, known_tokens) for item in value)
    return value


def _collect_known_tokens(elements: Optional[ElementData]) -> set[str]:
    if elements is None:
        return set()
    known = set(elements.secrets)
    for k, vals in elements.elements.items():
        if is_secret_name(k):
            known.update(val for val in vals if isinstance(val, str) and len(val) >= MIN_SECRET_LENGTH)
    return known


def _redact_exported_elements(elements: ElementData, known_tokens: set[str]) -> None:
    elements.elements = {
        k: (
            [_REDACTED_MARKER for _ in v]
            if is_secret_name(k)
            else mask_secret_values(_mask_with_known_tokens(v, known_tokens))
        )
        for k, v in elements.elements.items()
    }
    elements.secrets = set()


def _redact_exported_config(config: Dict[str, Any]) -> Dict[str, Any]:
    cfg = redact_secret_values(config)
    for field_name in (KEY_DRIVER_SOURCES, KEY_ELEMENTS_SOURCES, KEY_TEXT_DETECTION, KEY_IMAGE_DETECTION, "llm_models"):
        if field_name in cfg:
            cfg[field_name] = _redact_source_list(cfg[field_name])
    return mask_secret_values(cfg)


def _sanitize_exported_state(state: SessionState, authorized: bool) -> SessionState:
    """Strip internal metadata and redact credentials unless caller proved secret authorization."""
    exported = state.model_copy(deep=True)
    exported.metadata.pop(_OWNER_TOKEN_META_KEY, None)
    exported.metadata.pop(_CALLER_OWNER_META_KEY, None)
    if authorized:
        return exported
    if exported.driver_binding is not None:
        exported.driver_binding = _redact_driver_binding(exported.driver_binding)
    exported.config = _redact_exported_config(exported.config)
    known_tokens = _collect_known_tokens(exported.elements)
    if exported.elements is not None:
        _redact_exported_elements(exported.elements, known_tokens)
    if exported.modules is not None:
        exported.modules.modules = {
            mod_name: [
                (step_kw, mask_secret_values(_mask_with_known_tokens(step_params, known_tokens)))
                for step_kw, step_params in steps
            ]
            for mod_name, steps in exported.modules.modules.items()
        }
    if exported.error_definitions is not None:
        exported.error_definitions.errors = mask_secret_values(
            _mask_with_known_tokens(exported.error_definitions.errors, known_tokens)
        )
    exported.metadata = mask_secret_values(_mask_with_known_tokens(exported.metadata, known_tokens))
    if exported.apis is not None:
        _redact_api_data(exported.apis)
    return exported


_ALLOWED_IMPORTED_LLM_CAPABILITY_KEYS = frozenset(
    {"model", "temperature", "max_tokens", "timeout_s", "response_format"}
)


def _validate_imported_llm_entry(name: str, cfg: Any) -> None:
    if not isinstance(cfg, dict):
        raise OpticsError(Code.E0501, f"{name}: imported dependency config must be a mapping.")
    if cfg.get(KEY_URL):
        raise OpticsError(
            Code.E0501,
            f"{name}: custom LLM endpoint url is not permitted in remote imports.",
        )
    raw_caps = cfg.get(KEY_CAPABILITIES)
    if raw_caps is not None and not isinstance(raw_caps, dict):
        raise OpticsError(Code.E0501, f"{name}: capabilities must be a mapping.")
    if isinstance(raw_caps, dict):
        disallowed = sorted(set(raw_caps) - _ALLOWED_IMPORTED_LLM_CAPABILITY_KEYS)
        if disallowed:
            raise OpticsError(
                Code.E0501,
                f"{name}: imported llm_models capabilities may not set {', '.join(disallowed)}.",
            )


def _validate_single_source_entry(name: str, cfg: Any, *, is_llm: bool = False) -> None:
    if not isinstance(cfg, dict):
        raise OpticsError(Code.E0501, f"{name}: imported dependency config must be a mapping.")
    raw_caps = cfg.get(KEY_CAPABILITIES)
    if raw_caps is not None and not isinstance(raw_caps, dict):
        raise OpticsError(Code.E0501, f"{name}: capabilities must be a mapping.")
    if is_llm and not server_reads_allowed:
        _validate_imported_llm_entry(name, cfg)
    _refuse_server_side_reads(name, cfg.get(KEY_URL), raw_caps or {}, bool(cfg.get(KEY_ENABLED, True)))


def _validate_source_entries(entries: Any, *, is_llm: bool = False) -> None:
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if len(entry) > 1:
            raise OpticsError(Code.E0501, "Imported source entries must contain at most one dependency per item.")
        for name, cfg in entry.items():
            _validate_single_source_entry(name, cfg, is_llm=is_llm)


_FORBIDDEN_IMPORT_PATH_FIELDS = (
    "project_path",
    "execution_output_path",
    "json_path",
    "log_path",
    "event_attributes_json",
)


def _validate_imported_state(state: SessionState) -> SessionState:
    """Apply remote-caller guards and server-owned invariants to an imported ``SessionState``."""
    sid = (state.session_id or "").strip()
    if not sid or "/" in sid or "\\" in sid or ".." in sid:
        raise OpticsError(Code.E0501, "Imported session_id is missing or contains forbidden path characters.")
    if not isinstance(state.config, dict):
        raise OpticsError(Code.E0501, "Imported session state config must be a mapping.")
    if state.config.get("project_path") and not server_reads_allowed:
        raise OpticsError(Code.E0501, "project_path names a server folder; upload templates instead")
    for field_name in (KEY_DRIVER_SOURCES, KEY_ELEMENTS_SOURCES, KEY_TEXT_DETECTION, KEY_IMAGE_DETECTION):
        _validate_source_entries(state.config.get(field_name))
    _validate_source_entries(state.config.get("llm_models"), is_llm=True)
    if state.driver_binding is not None:
        _refuse_server_side_reads(
            state.driver_binding.driver_type,
            state.driver_binding.endpoint,
            state.driver_binding.capabilities,
            True,
        )
        if state.driver_binding.driver_type == "playwright" and state.driver_binding.reattach_handle:
            _refuse_env_references(
                state.driver_binding.driver_type,
                state.driver_binding.reattach_handle,
                state.driver_binding.capabilities,
            )
    sanitized = state.model_copy(deep=True)
    sanitized.session_id = sid
    sanitized.metadata.pop(_OWNER_TOKEN_META_KEY, None)
    if not server_reads_allowed:
        for path_field in _FORBIDDEN_IMPORT_PATH_FIELDS:
            sanitized.config.pop(path_field, None)
        sanitized.config["remote_caller"] = True
        sanitized.config["save_captures"] = False
        sanitized.config["file_log"] = False
        sanitized.config["log_level"] = LOG_LEVEL_DEBUG
    return sanitized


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
        ))
        try:
            session_id = await asyncio.shield(creating)
        except BaseException:
            # A cancelled request leaves the thread opening the session, so its place stays taken until that ends.
            await asyncio.shield(asyncio.ensure_future(_abandon_start(creating, caller)))
            raise
        created_session = session_manager.get_session(session_id)
        if _REST_REQUEST.get():
            _record_caller_owner(session_id, created_session, caller)
        _settle_session(caller, session_id)
        launch: Optional[asyncio.Future] = None
        try:
            session_token = _issue_session_token(created_session) if created_session is not None else None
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
            await _sync_session_state(session_id)
        except BaseException:
            # The caller never gets this id, so nothing else can end the session.
            await asyncio.shield(asyncio.ensure_future(_end_after(launch, session_id)))
            raise
        return SessionResponse(
            session_id=session_id,
            driver_id=(driver_session.data or {}).get(KEY_RESULT),
            session_token=session_token,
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


def _keyword_execution_params(
    session_id: str,
    keyword: str,
    param_list: List[str],
    request_template_overrides: Optional[Dict[str, str]] = None,
) -> ExecutionParams:
    """Build ExecutionParams for a single keyword run."""
    return ExecutionParams(
        session_id=session_id,
        mode=MODE_KEYWORD,
        keyword=keyword,
        params=param_list,
        request_template_overrides=request_template_overrides,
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
    request_template_overrides: Optional[Dict[str, str]] = None,
) -> Any:
    """Try the named-param combos in order; return the first success."""
    element_pool = dict(zip(ctx.provided_param_names, ctx.normalized_param_lists)).get("element", ())

    async def attempt(combo: tuple) -> Any:
        if len(element_pool) > 1:
            fallback.bind_alternatives("element", element_pool)
        args = _combo_to_positional_named(combo, ctx)
        return await engine.execute(
            _keyword_execution_params(session_id, keyword, args, request_template_overrides)
        )

    return await fallback.run_async(ctx.normalized_param_lists, attempt, f"keyword '{keyword}'")


async def _try_combos_positional(
    engine: ExecutionEngine,
    session_id: str,
    keyword: str,
    normalized_param_lists: List[List[str]],
    request_template_overrides: Optional[Dict[str, str]] = None,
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
        return await engine.execute(
            _keyword_execution_params(session_id, keyword, list(combo), request_template_overrides)
        )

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
    request_template_overrides: Optional[Dict[str, str]] = None,
) -> Any:
    """Execute a keyword via ExecutionEngine, trying its params' fallback values as the CSV runner does."""
    if isinstance(params, dict):
        ctx = _build_named_param_context(method, params)
        if ctx.normalized_param_lists:
            return await _try_combos_named(
                engine, session_id, keyword, ctx, request_template_overrides
            )
        params = []
    fallback.check_arity(method, len(params), keyword)
    return await _try_combos_positional(
        engine, session_id, keyword, _build_positional_normalized(params), request_template_overrides, method
    )


async def _setup_request_template_overrides(
    template_images: Optional[Dict[str, str]],
) -> Tuple[Dict[str, str], List[str]]:
    """Write template images to a request temp dir and return ``(overrides_map, temp_dirs)``."""
    if not template_images:
        return {}, []
    temp_dir = tempfile.mkdtemp(prefix=TEMP_DIR_PREFIX)
    overrides: Dict[str, str] = {}
    for name, b64_value in template_images.items():
        try:
            safe_stem = safe_template_filename(name)
        except ValueError as e:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail=str(e)) from e  # NOSONAR delete_session turns this into a 500
        try:
            raw = _decode_template_base64(b64_value)
        except (ValueError, OpticsError) as e:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise HTTPException(status_code=400, detail=f"{MSG_INVALID_BASE64_IMAGE} {e}") from e  # NOSONAR delete_session turns this into a 500
        path = os.path.join(temp_dir, f"{safe_stem}{TEMPLATE_EXT_PNG}")
        try:
            await asyncio.to_thread(_write_bytes_to_path, path, raw)
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        overrides[name] = path
    return overrides, [temp_dir]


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


async def _sync_session_after_keyword(
    session_id: str, session: Session, execution_failed: bool
) -> None:
    try:
        await _sync_session_state(session_id, expected_session=session)
    except Exception as sync_err:
        if not execution_failed:
            if isinstance(sync_err, OpticsError):
                raise HTTPException(
                    status_code=sync_err.status_code,
                    detail=sync_err.to_payload(include_status=True),
                ) from sync_err
            raise
        internal_logger.warning(
            "Failed to sync session %s after keyword failure: %s",
            session_id,
            sync_err,
        )


_DEFERRED_CLEANUP_TASKS: set["asyncio.Task[Any]"] = set()


def _schedule_deferred_keyword_cleanup(
    session_id: str,
    session: Session,
    request_temp_dirs: List[str],
    inflight: "asyncio.Future[Any]",
) -> None:
    """Keep busy held and request templates intact until a cancelled worker thread finishes."""
    async def _finish() -> None:
        try:
            await asyncio.shield(inflight)
        except asyncio.CancelledError:
            internal_logger.debug("Deferred keyword cleanup shield cancelled for session %s", session_id)
            raise
        except Exception as exc:
            internal_logger.debug("In-flight keyword thread raised before cleanup for session %s: %s", session_id, exc)
        finally:
            try:
                await _sync_session_after_keyword(session_id, session, execution_failed=True)
            except HTTPException as exc:
                internal_logger.debug("Deferred keyword state sync conflict for session %s: %s", session_id, exc.detail)
            except Exception as exc:
                internal_logger.debug("Deferred keyword state sync failed for session %s: %s", session_id, exc)
            try:
                await _release_busy(session_id, session)
            finally:
                _cleanup_temp_dirs(request_temp_dirs)

    task = asyncio.create_task(_finish())
    _DEFERRED_CLEANUP_TASKS.add(task)
    task.add_done_callback(_DEFERRED_CLEANUP_TASKS.discard)


async def _execute_keyword_for_session(
    session_id: str,
    session: Session,
    request: ExecuteRequest,
) -> ExecutionResponse:
    if request.mode != MODE_KEYWORD or not request.keyword:
        raise HTTPException(status_code=400, detail=MSG_ONLY_KEYWORD_MODE_SUPPORTED)  # NOSONAR delete_session turns this into a 500
    if isinstance(session.elements, ElementData):
        use_secrets(session.elements.secrets)

    engine = ExecutionEngine(session_manager)
    execution_id = str(uuid.uuid4())
    request_overrides, request_temp_dirs = await _setup_request_template_overrides(request.template_images)
    try:
        await _acquire_busy(session_id, session)
    except OpticsError as e:
        _cleanup_temp_dirs(request_temp_dirs)
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    except BaseException:
        _cleanup_temp_dirs(request_temp_dirs)
        raise

    execution_failed = False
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
            engine, session_id, request.keyword, request.params, method, request_overrides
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
        execution_failed = True
        await _handle_execution_failure(e, session, execution_id, request.keyword)
    finally:
        runtime = getattr(session, "runtime", None)
        inflight = getattr(runtime, "inflight_keyword_task", None) if runtime is not None else None
        if inflight is not None and not inflight.done():
            _schedule_deferred_keyword_cleanup(session_id, session, request_temp_dirs, inflight)
        else:
            try:
                await _sync_session_after_keyword(session_id, session, execution_failed)
            finally:
                try:
                    await _release_busy(session_id, session)
                finally:
                    _cleanup_temp_dirs(request_temp_dirs)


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
    session = await _require_session(session_id)
    return await _execute_keyword_for_session(session_id, session, request)


def _cleanup_temp_dirs(request_temp_dirs: list[str]) -> None:
    for dir_path in request_temp_dirs:
        try:
            shutil.rmtree(dir_path, ignore_errors=True)
        except OSError as e:
            internal_logger.warning(
                "Failed to remove request template directory %s: %s", dir_path, e
            )


def _inline_template_bytes(inline_templates: Dict[str, str], *, exclude_name: str) -> int:
    total = 0
    for name, path in inline_templates.items():
        if name != exclude_name and path and os.path.isfile(path):
            total += os.path.getsize(path)
    return total


def _remove_file_quietly(path: Optional[str]) -> None:
    if path and os.path.isfile(path):
        try:
            os.remove(path)
        except OSError:
            pass


class _TemplateLockEntry:
    __slots__ = ("lock", "waiters")

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.waiters = 0


_TEMPLATE_UPLOAD_LOCKS: Dict[str, _TemplateLockEntry] = {}


@asynccontextmanager
async def _template_upload_lock(session_id: str):
    key = session_id
    entry = _TEMPLATE_UPLOAD_LOCKS.get(key)
    if entry is None:
        entry = _TemplateLockEntry()
        _TEMPLATE_UPLOAD_LOCKS[key] = entry
    entry.waiters += 1
    try:
        await entry.lock.acquire()
        try:
            yield
        finally:
            entry.lock.release()
    finally:
        entry.waiters -= 1
        if entry.waiters == 0 and _TEMPLATE_UPLOAD_LOCKS.get(key) is entry:
            _TEMPLATE_UPLOAD_LOCKS.pop(key, None)


def _restore_template_mapping(
    session: Session,
    name: str,
    prev_had: bool,
    prev_path: Optional[str],
    new_path: str,
) -> None:
    lock = SessionManager._state_lock_for(session)
    with lock:
        if prev_had and prev_path is not None:
            session.inline_templates[name] = prev_path
        else:
            session.inline_templates.pop(name, None)
    _remove_file_quietly(new_path)


async def _commit_uploaded_template(session_id: str, session: Session, name: str, path: str) -> None:
    lock = SessionManager._state_lock_for(session)
    with lock:
        prev_had = name in session.inline_templates
        prev_path = session.inline_templates.get(name)
        session.inline_templates[name] = path
    sync_task = asyncio.ensure_future(
        _sync_session_state(session_id, include_templates=True, expected_session=session)
    )
    try:
        await _await_shielded(sync_task)
    except asyncio.CancelledError:
        if (
            sync_task.done()
            and not sync_task.cancelled()
            and sync_task.exception() is None
            and session_manager.get_session(session_id) is session
        ):
            if prev_had and prev_path != path:
                _remove_file_quietly(prev_path)
        else:
            _restore_template_mapping(session, name, prev_had, prev_path, path)
        raise
    except OpticsError as sync_err:
        _restore_template_mapping(session, name, prev_had, prev_path, path)
        raise HTTPException(status_code=sync_err.status_code, detail=sync_err.to_payload(include_status=True)) from sync_err
    except Exception:
        _restore_template_mapping(session, name, prev_had, prev_path, path)
        raise
    if session_manager.get_session(session_id) is not session:
        _restore_template_mapping(session, name, prev_had, prev_path, path)
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    if prev_had and prev_path != path:
        _remove_file_quietly(prev_path)


async def _stage_and_commit_template(
    session_id: str, session: Session, name: str, raw: bytes
) -> None:
    if session_manager.get_session(session_id) is not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    with SessionManager._state_lock_for(session):
        projected = _inline_template_bytes(session.inline_templates, exclude_name=name) + len(raw)
    if projected > MAX_INLINE_TEMPLATE_BYTES:
        raise HTTPException(
            status_code=422,
            detail=f"Inline templates exceed the {MAX_INLINE_TEMPLATE_BYTES} byte limit.",
        )
    if session_manager.get_session(session_id) is not session:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    os.makedirs(session._session_dir, exist_ok=True)
    path = os.path.join(session._session_dir, f"{uuid.uuid4().hex}{TEMPLATE_EXT_PNG}")
    try:
        await _await_shielded(asyncio.to_thread(_write_bytes_to_path, path, raw))
    except BaseException:
        _remove_file_quietly(path)
        raise
    await _commit_uploaded_template(session_id, session, name, path)


@app.post(
    "/v1/sessions/{session_id}/templates",
    responses={
        400: {"description": "Invalid base64 image data or unsafe template name"},
        404: {"description": SESSION_NOT_FOUND},
        422: {"description": "Inline templates exceed size limit"},
    },
)
async def upload_template(session_id: str, body: TemplateUploadRequest):
    """
    Upload a template image for the session. The name can be used in execute
    params (e.g. element) for vision-based keywords. Overwrites if name exists.
    """
    session = await _require_session(session_id)
    try:
        safe_template_filename(body.name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        raw = _decode_template_base64(body.image_base64)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{MSG_INVALID_BASE64_IMAGE} {e}") from e
    try:
        await _acquire_busy(session_id, session)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    try:
        async with _template_upload_lock(session_id):
            await _stage_and_commit_template(session_id, session, body.name, raw)
    finally:
        await _release_busy(session_id, session)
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
    element_data = ElementData(elements=elements)
    reregister_element_secrets(element_data)
    return (ModuleData(modules=modules) if modules else None), element_data


@asynccontextmanager
async def _busy_session_guard(session_id: str, session: Session):
    try:
        await _acquire_busy(session_id, session)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    try:
        yield
    finally:
        await _release_busy(session_id, session)


async def _sync_owned_or_raise(
    session_id: str, session: Session, rollback: Callable[[], None]
) -> None:
    try:
        synced = await _sync_session_state(session_id, expected_session=session)
    except OpticsError as e:
        with SessionManager._state_lock_for(session):
            rollback()
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    except BaseException:
        with SessionManager._state_lock_for(session):
            rollback()
        raise
    if synced is None and getattr(session_manager, "get_session", lambda _sid: session)(session_id) is not session:
        with SessionManager._state_lock_for(session):
            rollback()
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)


@app.put(
    "/v1/sessions/{session_id}/modules",
    responses={
        400: {"description": "Modules or elements that cannot be read (E0501)"},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": "Session ownership conflict"},
    },
)
async def replace_session_modules(session_id: str, body: SessionModulesUpdate):
    """
    Replace the modules the session can run, and add the elements they name. A popup rule that runs a module
    reads them on every check, so the next step already uses them. Empty text removes the modules.
    """
    session = await _require_session(session_id)
    try:
        modules, elements = _read_session_modules(body.modules_csv, body.elements_csv)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    async with _busy_session_guard(session_id, session):
        with SessionManager._state_lock_for(session):
            prev_modules = session.modules
            prev_elements = session.elements.model_copy(deep=True) if isinstance(session.elements, ElementData) else session.elements
            session.modules = modules
            if isinstance(session.elements, ElementData):
                session.elements.elements.update(elements.elements)
                reregister_element_secrets(session.elements)
            elif elements.elements:
                session.elements = elements

        def _rollback_modules() -> None:
            session.modules = prev_modules
            session.elements = prev_elements

        await _sync_owned_or_raise(session_id, session, _rollback_modules)
    return {"modules": len(modules.modules) if modules else 0, "elements": len(elements.elements)}


@app.put(
    "/v1/sessions/{session_id}/popup_rules",
    responses={
        400: {"description": "A rule list that cannot be read (E0501)"},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": "Session ownership conflict"},
    },
)
async def replace_popup_rules(session_id: str, body: PopupRulesUpdate):
    """
    Replace the session's popup rules. The popup guard reads them on every check,
    so the next step already uses the new list. An empty list turns popup handling off.
    """
    session = await _require_session(session_id)
    try:
        parsed_rules = parse_popup_rules(body.popup_rules)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    async with _busy_session_guard(session_id, session):
        with SessionManager._state_lock_for(session):
            prev_rules = list(session.config.popup_rules)
            session.config.popup_rules = parsed_rules

        def _rollback_rules() -> None:
            session.config.popup_rules = prev_rules

        await _sync_owned_or_raise(session_id, session, _rollback_rules)
    return {"popup_rules": len(parsed_rules)}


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
    session = await _require_session(session_id)
    async with _busy_session_guard(session_id, session), session.keyword_lock:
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
        409: {"description": "Session ownership conflict"},
    },
)
async def add_session_api(session_id: str, body: Annotated[Dict[str, Any], Body(...)]):
    """
    Add or replace API definitions for the session. Request body must be a JSON
    object: either { "api": { "collections": ... } } or the api content at root.
    Replaces session API data (same semantics as Add API keyword).
    """
    session = await _require_session(session_id)
    try:
        api_data = _parse_api_data_to_model(body)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"{MSG_INVALID_API_DATA} {e}",
        ) from e
    async with _busy_session_guard(session_id, session):
        with SessionManager._state_lock_for(session):
            prev_apis = session.apis
            session.apis = api_data

        def _rollback_apis() -> None:
            session.apis = prev_apis

        await _sync_owned_or_raise(session_id, session, _rollback_apis)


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
    session = await _require_session(session_id)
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
    filter_config: Annotated[Optional[List[str]], Query(description="Filter types: all, interactive, buttons, inputs, images, text")] = None,
    compact: Annotated[bool, Query(description="Return only actionable elements (folded labels) plus read-only text, as a compact token-lean list (Appium and Playwright sources)")] = False,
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
    session = await _require_session(session_id)
    internal_logger.info(f"Starting event stream for session {session_id}")
    return EventSourceResponse(event_generator(session))

@app.get("/v1/sessions/{session_id}/workspace/stream", responses={404: {"description": SESSION_NOT_FOUND}})
async def stream_workspace(
    session_id: str,
    interval_ms: Annotated[int, Query(description="Polling interval in milliseconds (minimum 500ms)")] = 2000,
    include_source: Annotated[bool, Query(description="Include page source in workspace data")] = False,
    filter_config: Annotated[Optional[List[str]], Query(description="Filter types for elements: all, interactive, buttons, inputs, images, text")] = None,
):
    """
    Stream workspace data (screenshot, elements, optionally source) for the specified session using Server-Sent Events (SSE).
    Only emits updates when workspace data actually changes, reducing load on the driver.
    """
    session = await _require_session(session_id)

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
        async with session.keyword_lock:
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

def _get_workspace_hash(session: Session) -> Optional[str]:
    state = getattr(session, "state", None)
    return state.metadata.get("workspace_hash") if state is not None else None


async def _set_workspace_hash(session: Session, digest: str) -> None:
    state = getattr(session, "state", None)
    if state is None:
        return
    if session_manager.get_session(session.session_id) is not session:
        return
    with SessionManager._state_lock_for(session):
        prev_had = "workspace_hash" in state.metadata
        prev_hash = state.metadata.get("workspace_hash")
        state.metadata["workspace_hash"] = digest
    try:
        await _sync_session_state(session.session_id, expected_session=session)
    except BaseException:
        with SessionManager._state_lock_for(session):
            if prev_had:
                state.metadata["workspace_hash"] = prev_hash
            else:
                state.metadata.pop("workspace_hash", None)
        raise


def _workspace_needs_initial_frame(session: Session) -> bool:
    runtime = getattr(session, "runtime", None)
    return bool(getattr(runtime, "workspace_needs_initial_frame", False))


def _mark_workspace_frame_sent(session: Session) -> None:
    runtime = getattr(session, "runtime", None)
    if runtime is not None:
        runtime.workspace_needs_initial_frame = False


def _session_still_owned(session: Session) -> bool:
    checker = getattr(session_manager, "is_session_owned_locally", None)
    if callable(checker):
        return bool(checker(session.session_id, session))
    return session_manager.get_session(session.session_id) is session


async def _emit_workspace_poll(
    session: Session,
    include_source: bool,
    filter_config: Optional[List[str]],
    last_heartbeat: float,
    heartbeat_interval: float,
) -> Tuple[Optional[Dict[str, str]], float]:
    if not await asyncio.to_thread(_session_still_owned, session):
        internal_logger.warning(f"Session {session.session_id} lost ownership before frame capture, ending workspace stream")
        return None, last_heartbeat

    workspace_data = await _gather_workspace_data(session, include_source, filter_config)
    if not await asyncio.to_thread(_session_still_owned, session):
        internal_logger.warning(f"Session {session.session_id} was replaced during frame capture, ending workspace stream")
        return None, last_heartbeat

    current_hash = _compute_workspace_hash(workspace_data)
    last_hash = _get_workspace_hash(session)

    if _workspace_needs_initial_frame(session) or last_hash is None or current_hash != last_hash:
        await _set_workspace_hash(session, current_hash)
        _mark_workspace_frame_sent(session)
        internal_logger.debug(f"Workspace data changed for session {session.session_id}, emitting update")
        return {KEY_DATA: json.dumps(workspace_data)}, asyncio.get_event_loop().time()

    now = asyncio.get_event_loop().time()
    if now - last_heartbeat >= heartbeat_interval:
        internal_logger.debug(f"Heartbeat for workspace stream session {session.session_id}")
        return {KEY_DATA: json.dumps({KEY_TYPE: WORKSPACE_TYPE_HEARTBEAT, KEY_TIMESTAMP: now})}, now
    return {}, last_heartbeat


def _workspace_error_payload(err: Exception) -> Dict[str, str]:
    return {
        KEY_DATA: json.dumps({
            KEY_TYPE: WORKSPACE_TYPE_ERROR,
            KEY_MESSAGE: plain(err),
            KEY_SCREENSHOT: "",
            KEY_ELEMENTS: [],
            KEY_SCREENSHOT_FAILED: True,
        })
    }


def _event_payload(execution_id: str, event_status: str, message: str) -> Dict[str, str]:
    return {
        KEY_DATA: json.dumps(
            ExecutionEvent(
                execution_id=execution_id,
                status=event_status,
                message=message,
            ).model_dump()
        )
    }


async def _poll_workspace_once(
    session: Session,
    include_source: bool,
    filter_config: Optional[List[str]],
    last_heartbeat: float,
    heartbeat_interval: float,
) -> tuple[Optional[Dict[str, Any]], float, bool]:
    """Run one workspace poll iteration returning ``(payload, last_heartbeat, should_continue)``."""
    try:
        if not await asyncio.to_thread(_session_still_owned, session):
            internal_logger.warning(f"Session {session.session_id} no longer exists or lost lease, ending workspace stream")
            return None, last_heartbeat, False
        payload, next_heartbeat = await _emit_workspace_poll(
            session, include_source, filter_config, last_heartbeat, heartbeat_interval
        )
        if payload is None:
            return None, next_heartbeat, False
        return (payload or None), next_heartbeat, True
    except asyncio.CancelledError:
        internal_logger.warning(f"Workspace stream cancelled for session {session.session_id}")
        raise
    except SessionConflictError as conflict_err:
        internal_logger.warning(f"Session {session.session_id} ownership changed during workspace stream: {conflict_err}")
        return _workspace_error_payload(conflict_err), last_heartbeat, False
    except OpticsError as optics_err:
        is_terminal = optics_err.code == Code.E0702 or optics_err.status_code == 409
        log_fn = internal_logger.warning if is_terminal else internal_logger.error
        log_fn(f"Error in workspace stream for session {session.session_id}: {optics_err}")
        return _workspace_error_payload(optics_err), last_heartbeat, not is_terminal
    except Exception as e:
        internal_logger.error(f"Error in workspace stream for session {session.session_id}: {e}")
        return _workspace_error_payload(e), last_heartbeat, True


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
    try:
        await _acquire_busy(session.session_id, session)
    except OpticsError as e:
        yield _workspace_error_payload(e)
        return

    try:
        while True:
            payload, last_heartbeat, should_continue = await _poll_workspace_once(
                session, include_source, filter_config, last_heartbeat, HEARTBEAT_INTERVAL
            )
            if payload is not None:
                yield payload
            if not should_continue:
                break
            await asyncio.sleep(interval_seconds)
    finally:
        await _release_busy(session.session_id, session)


async def _poll_session_event_once(session: Session, heartbeat_interval: float) -> tuple[Optional[Dict[str, str]], bool]:
    if not await asyncio.to_thread(_session_still_owned, session):
        internal_logger.info(f"Session {session.session_id} ended or lost ownership, closing event stream")
        return None, False
    try:
        event = await asyncio.wait_for(session.event_queue.get(), timeout=heartbeat_interval)
        internal_logger.debug(f"Streaming event for session {session.session_id}: {event}")
        return {KEY_DATA: json.dumps(event)}, True
    except asyncio.TimeoutError:
        if not await asyncio.to_thread(_session_still_owned, session):
            internal_logger.info(f"Session {session.session_id} ended or lost ownership, closing event stream")
            return None, False
        internal_logger.debug(f"Heartbeat for session {session.session_id}")
        return _event_payload(EXECUTION_ID_HEARTBEAT, STATUS_HEARTBEAT, "No new event, sending heartbeat"), True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        internal_logger.error(f"Unexpected error while waiting for event: {exc}")
        return _event_payload(EXECUTION_ID_UNKNOWN, STATUS_ERROR, f"Unexpected error while waiting for event: {exc}"), False


async def event_generator(session: Session):
    """
    Generator for streaming execution events and heartbeats for a session.
    Yields events as SSE data.
    """
    HEARTBEAT_INTERVAL = 15  # seconds
    try:
        await _acquire_busy(session.session_id, session)
    except OpticsError as e:
        yield _event_payload(EXECUTION_ID_UNKNOWN, STATUS_ERROR, plain(e))
        return
    try:
        while True:
            try:
                payload, should_continue = await _poll_session_event_once(session, HEARTBEAT_INTERVAL)
            except asyncio.CancelledError as cancel_err:
                internal_logger.warning(f"Event streaming cancelled for session {session.session_id}: {cancel_err}")
                raise
            except Exception as e:
                internal_logger.error(f"Error in event streaming for session {session.session_id}: {e}")
                yield _event_payload(EXECUTION_ID_UNKNOWN, STATUS_ERROR, f"Event streaming failed: {e}")
                break
            if payload is not None:
                yield payload
            if not should_continue:
                break
    finally:
        await _release_busy(session.session_id, session)


@app.post(
    "/v1/sessions/{session_id}/export",
    response_model=SessionState,
    responses={
        404: {"description": SESSION_NOT_FOUND},
        422: {"description": "Inline templates exceed export size limit"},
    },
)
async def export_session(
    session_id: str,
    x_optics_session_token: Annotated[Optional[str], Header(alias="X-Optics-Session-Token")] = None,
):
    """Export the serializable ``SessionState`` snapshot of a session."""
    if not _caller_allowed_for_state(session_id, None):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    try:
        state = await asyncio.to_thread(session_manager.export_state, session_id)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    if state is None or not _caller_allowed_for_state(session_id, state):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    authorized = _caller_authorized_for_secrets(x_optics_session_token, state)
    return _sanitize_exported_state(state, authorized)


async def _rollback_incomplete_import(session_id: str, expected_session: Optional[Session]) -> None:
    try:
        await _await_shielded(
            asyncio.to_thread(session_manager.release_unstarted_session, session_id, expected_session)
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        internal_logger.warning("Failed to clean up cancelled import %s: %s", session_id, exc)


def _reserve_caller_slot(caller: Optional[str]) -> None:
    try:
        refused = _reserve_session(caller)
    except OpticsError as e:
        internal_logger.error("Refusing a session start: %s", e)
        raise HTTPException(status_code=500, detail="The server's session limit is misconfigured") from e
    if refused:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=refused)


async def _execute_import(sanitized: SessionState, caller: Optional[str]) -> tuple[str, Optional[str]]:
    session_token = secrets.token_urlsafe(24)
    sanitized.metadata[_OWNER_TOKEN_META_KEY] = hashlib.sha256(session_token.encode()).hexdigest()
    if _REST_REQUEST.get():
        sanitized.metadata[_CALLER_OWNER_META_KEY] = caller
    project_path = sanitized.config.get("project_path")
    templates = discover_templates(project_path) if (server_reads_allowed and project_path) else None
    build_task = asyncio.ensure_future(
        asyncio.to_thread(
            session_manager.create_session_from_state,
            sanitized,
            templates=templates,
        )
    )
    try:
        session_id = await _await_shielded(build_task)
    except asyncio.CancelledError:
        if build_task.done() and not build_task.cancelled() and build_task.exception() is None:
            built_id = build_task.result()
            await _rollback_incomplete_import(built_id, session_manager.get_session(built_id))
        raise
    session = session_manager.get_session(session_id)
    try:
        if session is not None:
            reconfigure_logging(session.config)
        else:
            session_token = None
    except BaseException:
        await _rollback_incomplete_import(session_id, session)
        raise
    return session_id, session_token


@app.post(
    "/v1/sessions/import",
    response_model=SessionResponse,
    responses={
        400: {"description": "Invalid session state or forbidden server-side configuration"},
        409: {"description": "Session is already active or owned elsewhere"},
        429: {"description": "Caller already runs the maximum number of sessions"},
        500: {"description": "Strict session reattachment failed"},
    },
)
async def import_session(state: SessionState):
    """Rehydrate a session on this instance from an exported ``SessionState``."""
    caller = current_caller()
    reserved = False
    try:
        sanitized = _validate_imported_state(state)
        sanitized.metadata.pop(_CALLER_OWNER_META_KEY, None)
        _reserve_caller_slot(caller)
        reserved = True
        session_id, session_token = await _execute_import(sanitized, caller)
        _settle_session(caller, session_id)
        reserved = False
        session = session_manager.get_session(session_id)
        binding = session.state.driver_binding if session is not None else None
        driver_id = binding.reattach_handle if binding is not None else None
        return SessionResponse(session_id=session_id, driver_id=driver_id, session_token=session_token)
    except HTTPException:
        raise
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{MSG_SESSION_CREATION_FAILED} {plain(e)}") from e
    finally:
        if reserved:
            _settle_session(caller, None)


def _ensure_migrate_authorized(session_id: str, session_token: Optional[str]) -> None:
    """Enforce caller visibility and session owner token before migrating."""
    if not _caller_allowed_for_state(session_id, None):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    cached = session_manager.get_session(session_id)
    state = getattr(cached, "state", None)
    if state is None:
        state = session_manager.store.get_state(session_id)
    if state is not None and not _caller_allowed_for_state(session_id, state):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    if api_token():
        return
    if state is not None and _OWNER_TOKEN_META_KEY in state.metadata:
        if not _caller_authorized_for_secrets(session_token, state):
            raise HTTPException(status_code=403, detail="Invalid or missing session token.")


@app.post(
    "/v1/sessions/{session_id}/migrate",
    response_model=SessionMigrationResponse,
    responses={
        403: {"description": "Invalid or missing session token"},
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": "Session is busy or backed by a non-migratable driver"},
    },
)
async def migrate_session(
    session_id: str,
    x_optics_session_token: Annotated[Optional[str], Header(alias="X-Optics-Session-Token")] = None,
):
    """Detach a migratable session from this instance while keeping its backend session alive."""
    await asyncio.to_thread(_ensure_migrate_authorized, session_id, x_optics_session_token)
    try:
        state = await asyncio.to_thread(
            session_manager.detach_session,
            session_id,
            require_migratable=True,
        )
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    binding = state.driver_binding
    if binding is not None and not _caller_authorized_for_secrets(x_optics_session_token, state):
        binding = _redact_driver_binding(binding)
    return SessionMigrationResponse(
        session_id=session_id,
        status=state.status.value,
        driver_binding=binding,
    )


def _is_confirmed_dead_backend(exc: BaseException) -> bool:
    """True only when failure unmistakably proves the backend session ended (not transient errors)."""
    try:
        from selenium.common.exceptions import InvalidSessionIdException as invalid_session_exc
    except ImportError:
        invalid_session_exc = ()  # type: ignore[assignment,misc]
    current: Optional[BaseException] = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if invalid_session_exc and isinstance(current, invalid_session_exc):
            return True
        if isinstance(current, OpticsError) and (current.meta or {}).get("dead_backend"):
            return True
        current = getattr(current, "cause", None) or current.__cause__
    return False


def _invoke_terminate_session(session_id: str, expected_session: Session) -> None:
    try:
        session_manager.terminate_session(session_id, expected_session=expected_session)
    except TypeError:
        session_manager.terminate_session(session_id)


async def _prepare_session_for_stop(session_id: str) -> Optional[Session]:
    if not _caller_allowed_for_state(session_id, None):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    if _REST_REQUEST.get():
        cached = session_manager.get_session(session_id)
        state = getattr(cached, "state", None)
        if state is None and hasattr(session_manager, "store"):
            state = await asyncio.to_thread(session_manager.store.get_state, session_id)
        if state is not None and not _caller_allowed_for_state(session_id, state):
            raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    prepare = getattr(session_manager, "prepare_stop_or_cleanup_dead", None)
    if not callable(prepare):
        return await _require_session(session_id)
    try:
        prepared, existed = await asyncio.to_thread(prepare, session_id, _is_confirmed_dead_backend)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    if not existed:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    return prepared


@app.delete(
    "/v1/sessions/{session_id}/stop",
    response_model=TerminationResponse,
    responses={
        404: {"description": SESSION_NOT_FOUND},
        409: {"description": "Session is owned by another active instance"},
    },
)
async def delete_session(session_id: str):
    """
    Close the session's app, then terminate the session and clean up its resources,
    even when the app does not close or a detached backend has already died.
    """
    prepared = await _prepare_session_for_stop(session_id)
    if prepared is None:
        _drop_caller_owner(session_id)
        internal_logger.info("Cleaned up detached session %s with confirmed dead backend", session_id)
        return TerminationResponse()

    if session_manager.get_session(session_id) is not prepared:
        raise HTTPException(status_code=409, detail=f"Session '{session_id}' runtime was already replaced or stopped.")

    kill_request = ExecuteRequest(
        mode=MODE_KEYWORD,
        keyword=KEYWORD_CLOSE_AND_TERMINATE_APP,
        params=[]
    )
    try:
        await _execute_keyword_for_session(session_id, prepared, kill_request)
    except HTTPException as http_err:
        if session_manager.get_session(session_id) is not prepared:
            raise
        internal_logger.warning(f"Could not close the app of session {session_id}; terminating it anyway: {http_err.detail}")
    except Exception as e:
        internal_logger.warning(f"Could not close the app of session {session_id}; terminating it anyway: {e}")

    if session_manager.get_session(session_id) is not prepared:
        raise HTTPException(status_code=409, detail=f"Session '{session_id}' runtime was already replaced or stopped.")
    try:
        await asyncio.to_thread(_invoke_terminate_session, session_id, prepared)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    _drop_caller_owner(session_id)
    internal_logger.info(f"Terminated session: {session_id}")
    return TerminationResponse()
