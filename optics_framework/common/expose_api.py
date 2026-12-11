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
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Annotated, Literal, Optional, Dict, Any, List, cast, Callable, Tuple, NamedTuple
from fastapi import FastAPI, HTTPException, Query, Body, Depends, Request
from fastapi import status
from fastapi.responses import JSONResponse, Response
from starlette.types import Receive, Scope, Send
from anyio import CancelScope, create_task_group
from pydantic import BaseModel, ValidationError, ConfigDict, field_validator, model_serializer
from sse_starlette.sse import EventSourceResponse
from optics_framework.common.session_manager import SessionManager, SessionParts, Session, SessionLimitReached
from optics_framework.common.session_store import ENV_MAX_SESSIONS, ENV_TRANSFER_KEY, LOCAL_ENDPOINT_PREFIX, InMemorySessionStore, SessionStore, require_capacity, store_from_env
from optics_framework.common.session_transfer import ExportedSession, MoveSession, SessionTransfer, TransferError
from optics_framework.common.models import ApiData, ElementData, ModuleData, parse_popup_rules
from optics_framework.common.execution import (
    ExecutionEngine,
    ExecutionParams,
)
from optics_framework.common.logging_config import internal_logger, reconfigure_logging, redact_secret_values, use_secrets, holding_logs_for_secret, mask_secrets
from optics_framework.common.http_guard import add_http_guards, api_token, current_caller
from optics_framework.common.server_metrics import add_metrics, observe_keyword
from optics_framework.common.server_ops import ServerState, add_probes, max_sessions, session_limit_reached
from optics_framework.common.image_decode import image_size
from optics_framework.common import fallback, locator_routes
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.config_handler import Config, DependencyConfig, env_names
from optics_framework.common.caller_policy import (
    refuse_local_capabilities,
    refuse_private_capabilities,
    refuse_remote_endpoint,
    refuse_tn3270_remote_target,
)
from optics_framework.common.runner.data_reader import csv_rows, elements_from_rows, modules_from_rows
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.common.runner.keyword_register import keyword_not_found
from optics_framework.common.runner.step_params import declared_signature, new_names, public_params
from optics_framework.common import utils
from optics_framework.common.utils import _is_list_type, encode_numpy_to_base64, env_number, redact_url
from optics_framework.api import Verifier
from optics_framework.api.keywords import KEYWORD_SOURCES, build_keywords
from optics_framework.api.flow_control import reads_environment
from optics_framework.helper import builder
from optics_framework.helper.execute import discover_templates
from optics_framework.helper.version import VERSION

session_manager = SessionManager()
_launches: set[asyncio.Future] = set()  # app launches still running, which shutdown must outlast


@asynccontextmanager
async def _end_sessions_on_shutdown(_app: FastAPI):
    """Shares sessions through the store the operator named, and at shutdown releases remote browsers and
    devices now instead of at their provider's idle timeout; with a store, only those no other server can take up."""
    _max_sessions_per_caller()
    store = store_from_env() or InMemorySessionStore()
    session_manager.share(store, _rebuild_session)
    session_manager.limit = max_sessions()
    try:
        yield
    finally:
        # a launch keeps running in its thread after its request is cancelled, so its driver opens late
        await asyncio.gather(*_launches, return_exceptions=True)
        await asyncio.to_thread(session_manager.terminate_all)
        session_manager.shared = None
        if isinstance(store, InMemorySessionStore):
            store.close()


def _note_client(request: Request) -> None:
    """A request that names a session shows that its client is there, so the devices of its start call stay open."""
    session = session_manager.get_session(request.path_params.get("session_id", ""))
    if session is not None:
        session.group.idle.asked()


app = FastAPI(title="Optics Framework API", version="1.0", lifespan=_end_sessions_on_shutdown, dependencies=[Depends(_note_client)])

@app.exception_handler(TransferError)
async def _transfer_error(_request, exc: TransferError):
    return JSONResponse(status_code=exc.status, content={"detail": str(exc)}, headers={"Cache-Control": "no-store"})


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
STREAM_HEARTBEAT_S = 15.0
KEYWORD_LAUNCH_APP = "launch_app"
KEY_RESULT = "result"
EXECUTION_ID_HEARTBEAT = "heartbeat"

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

    dep = DependencyConfig(enabled=enabled, url=url, capabilities=capabilities)
    _refuse_server_side_reads(name, dep.url, dep.capabilities, dep.enabled)
    return {name: dep}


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
    refuse_private_capabilities(capabilities, enabled=enabled)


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


def _get_keyword_parameters(meth: Callable[..., Any]) -> List[KeywordParameter]:
    """Extract parameter info from a method signature."""
    params = []
    for param in public_params(meth):
        pname = param.name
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
        params = _get_keyword_parameters(meth)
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


def _resolve_self_heal_settings(
    config: SessionConfig, defaults: tuple[bool, str | None, str | None] | None = None
) -> Tuple[bool, List[Dict[str, DependencyConfig]]]:
    """Resolve a session's effective self-heal enablement and llm_models config.

    Precedence, per field: explicit per-session request value > service-level env-var
    default > built-in default. A single serve/mcp process is multi-tenant, so a
    caller can enable/disable self-heal and choose its own LLM provider/model per
    session rather than being locked to the operator's choice. LLM credentials never
    flow through here — each engine reads its own credentials and endpoint from the
    process environment — so exposing provider/model per session adds no credential surface.
    """
    env_enabled, env_provider, env_model = defaults if defaults is not None else _env_self_heal_defaults()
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


def _session_parts(
    config: SessionConfig, defaults: tuple[bool, str | None, str | None] | None = None
) -> Tuple[SessionParts, Dict[str, List[Dict[str, DependencyConfig]]]]:
    """What a session is built from, with every check a remote caller's request goes through.

    A server that takes up a session another server started rebuilds it from the same request
    through this, so the stored request is trusted no more than it was when it arrived.
    """
    # Normalize incoming session config (supports deprecated string lists and new dict format)
    normalized = config.normalize_sources()
    ai_self_heal, llm_models = _resolve_self_heal_settings(config, defaults)
    if config.project_path and not server_reads_allowed:
        raise OpticsError(Code.E0501, "project_path names a server folder; upload templates with POST /v1/sessions/{session_id}/templates instead")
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
        ocr_while_waiting=config.ocr_while_waiting is not False,
        popup_rules=parse_popup_rules(config.popup_rules),
        permissions=config.permissions,
        devices=config.device_entries(),
    )
    templates = discover_templates(config.project_path) if config.project_path else None
    apis = _session_apis(config)
    modules, elements = _read_session_modules(config.modules_csv, config.elements_csv)
    return SessionParts(session_config, modules, elements, apis, templates), normalized


def _rebuild_session(recipe: Dict[str, Any]) -> SessionParts:
    return _session_parts(SessionConfig(**recipe), recipe.get("self_heal_defaults"))[0]


async def _finish_before_release[T](operation: Awaitable[T]) -> T:
    """A disconnected client cannot cancel a driver command already running on a thread."""
    task = asyncio.ensure_future(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        raise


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


def _reserve_session(caller: Optional[str], limit: Optional[int]) -> None:
    """Count a session the caller is starting; when the caller already runs its limit, count nothing and say why."""
    with _owners_lock:
        for ended in [sid for sid in _session_owners if session_manager.get_session(sid) is None]:
            del _session_owners[ended]
        running = sum(1 for owner in _session_owners.values() if owner == caller) + _starting.get(caller, 0)
        require_capacity(caller, running, limit)
        _starting[caller] = _starting.get(caller, 0) + 1


def _settle_session(caller: Optional[str], session_id: Optional[str]) -> None:
    """Turn the caller's reservation into the session it started, or drop it when the start failed."""
    with _owners_lock:
        _starting[caller] -= 1
        if session_id:
            _session_owners[session_id] = caller


async def _require_caller(session_id: str) -> None:
    if not _REST_REQUEST.get():
        return
    caller = current_caller()
    shared = session_manager.shared
    session = session_manager.get_session(session_id)
    owner_id = session.group.session_id if session is not None else session_id
    if shared is not None and (session is None or session.group.persisted):
        allowed = await asyncio.to_thread(shared.store.belongs_to, owner_id, caller)
    elif session is not None:
        allowed = _session_owners.get(owner_id) == caller
    else:
        allowed = _session_owners.get(session_id) == caller
    if not allowed:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)


def _caller_limit() -> int | None:
    try:
        return _max_sessions_per_caller()
    except OpticsError as exc:
        internal_logger.error("Refusing a session start: %s", exc)
        raise HTTPException(status_code=500, detail="The server's session limit is misconfigured") from exc


@asynccontextmanager
async def _leased_session(session_id: str, *, verify_driver: bool = False):
    """Keep the runtime leased until every thread this request started is finished."""
    await _require_caller(session_id)
    manager = session_manager
    acquire = asyncio.create_task(manager.take(session_id, verify_driver=verify_driver))
    try:
        session = await asyncio.shield(acquire)
    except asyncio.CancelledError:
        with CancelScope(shield=True):
            if await acquire is not None:
                await manager.give_back(session_id)
        raise
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    if session is None:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    try:
        with manager.driver_commands(session_id):
            yield session
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    finally:
        with CancelScope(shield=True):
            try:
                await _finish_before_release(manager.give_back(session_id))
            except OpticsError as e:
                raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e


async def _end_after(launch: Optional[asyncio.Future], session_id: str) -> None:
    """End the session when its launch is over: a launch that a cancelled request left running opens the driver late."""
    if launch:
        await asyncio.gather(launch, return_exceptions=True)
    await session_manager.stop(session_id, wait=False)


async def _open_runtime(parts: SessionParts, recipe: dict, slot: str | None = None) -> str:
    return await asyncio.to_thread(
        session_manager.create_session, parts.config, test_cases=None, modules=parts.modules,
        elements=parts.elements, apis=parts.apis, templates=parts.templates,
        recipe=recipe,
        start_slot=slot, devices=list(parts.config.devices), left_after_s=recipe.get("client_idle_s", 0),
    )


async def _create_for_caller(parts: SessionParts, recipe: dict) -> str:
    if not _REST_REQUEST.get():
        recipe["rest_exempt"] = True
        return await _open_runtime(parts, recipe)
    caller, limit = current_caller(), _caller_limit()
    shared = session_manager.shared
    if shared is not None:
        if caller is not None:
            recipe["rest_caller"] = caller
        if limit is None:
            return await _open_runtime(parts, recipe)
        async with _start_slot(shared.store, caller, limit) as slot:
            return await _open_runtime(parts, recipe, slot)

    _reserve_session(caller, limit)
    session_id = None
    try:
        session_id = await _open_runtime(parts, recipe)
        return session_id
    finally:
        _settle_session(caller, session_id)


@asynccontextmanager
async def _start_slot(store: SessionStore, caller: str | None, limit: int):
    token = uuid.uuid4().hex

    async def renew():
        while True:
            await asyncio.sleep(store.lease_s / 3)
            if not await asyncio.to_thread(store.renew_start, token):
                return

    try:
        await _finish_before_release(asyncio.to_thread(store.reserve_start, token, caller, limit))
        renewal = asyncio.create_task(renew())
        try:
            yield token
        finally:
            renewal.cancel()
            await asyncio.gather(renewal, return_exceptions=True)
    finally:
        with CancelScope(shield=True):
            await asyncio.to_thread(store.release_start, token)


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
    await asyncio.to_thread(session.connect)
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
        defaults = _env_self_heal_defaults()
        parts, normalized = _session_parts(config, defaults)
        session_config = parts.config
        devices = config.device_entries()
        recipe = {**config.model_dump(mode="json"), "self_heal_defaults": defaults, "client_idle_s": client_idle_s}
        creation = asyncio.create_task(_create_for_caller(parts, recipe))
        try:
            session_id = await asyncio.shield(creation)
        except asyncio.CancelledError:
            with CancelScope(shield=True):
                await _end_after(None, await creation)
            raise
        launch: Optional[asyncio.Future] = None
        try:
            reconfigure_logging(parts.config)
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
            launch.add_done_callback(_launches.discard)
            return await asyncio.shield(launch)
        except BaseException:
            # The caller never gets this id, so nothing else can end the session.
            with CancelScope(shield=True):
                await _finish_before_release(_end_after(launch, session_id))
            raise
    except (HTTPException, TransferError):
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
    """Replace the file only after every byte is ready for readers on other threads."""
    staged = tempfile.NamedTemporaryFile(dir=os.path.dirname(path), delete=False)
    try:
        with staged:
            staged.write(data)
        os.replace(staged.name, path)
    finally:
        if os.path.exists(staged.name):
            os.unlink(staged.name)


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
    params = new_names(method, params)
    sig = declared_signature(method) or inspect.signature(method)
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
        sources = [params.get("source"), params.get("file_path")]
    else:
        sources = [params[1] if len(params) > 1 else None]
    candidates = [item for source in sources for item in (source if isinstance(source, list) else [source])]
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
) -> Any:
    """Execute a keyword via ExecutionEngine, trying its params' fallback values as the CSV runner does."""
    if isinstance(params, dict):
        ctx = _build_named_param_context(method, params)
        if ctx.normalized_param_lists:
            return await _try_combos_named(engine, session_id, keyword, ctx)
        params = []
    fallback.check_arity(method, len(params), keyword)
    return await _try_combos_positional(engine, session_id, keyword, _build_positional_normalized(params), method)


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
    await session_manager.publish_event(session, ExecutionEvent(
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
    A ``${name}`` the session holds is replaced by its value; any other ``${...}`` is sent as written.
    Optional template_images: names to base64 image data for vision-based keywords.
    Returns execution status and result.
    """
    async with _leased_session(session_id) as session:
        return await _finish_before_release(_execute_in(session, session_id, request))


async def _execute_in(session: Session, session_id: str, request: ExecuteRequest) -> ExecutionResponse:
    if request.mode != MODE_KEYWORD or not request.keyword:
        raise HTTPException(status_code=400, detail=MSG_ONLY_KEYWORD_MODE_SUPPORTED)  # NOSONAR delete_session turns this into a 500
    if isinstance(session.elements, ElementData):
        use_secrets(session.elements.secrets)

    engine = ExecutionEngine(session_manager)
    execution_id = str(uuid.uuid4())
    request_temp_dirs = await _setup_request_template_overrides(session, request.template_images)

    try:
        await session_manager.publish_event(session, ExecutionEvent(
            execution_id=execution_id,
            status=STATUS_RUNNING,
            message=f"Starting keyword: {request.keyword}"
        ).model_dump())

        _one_device(session)
        keywords = build_keywords(session)
        keywords.action_keyword._start_popup_run()

        keyword_slug = "_".join(request.keyword.split()).lower()
        method = keywords.keyword_map.get(keyword_slug)

        if not method:
            raise keyword_not_found(request.keyword, keywords.keyword_map)
        params, store_as = _split_request_store_as(request.params)
        async with session.request_lock:  # a request reads the values that the request before it stored
            params = _with_held_values(session, method, params)
            _reject_server_env_read(keyword_slug, params)
            with observe_keyword(keyword_slug), holding_logs_for_secret(store_as):
                result = await _execute_keyword_with_fallback(engine, session_id, request.keyword, params, method)
                if store_as is not None:
                    utils.store_result(session.elements, store_as, result)

    except Exception as e:
        await _handle_execution_failure(e, session, execution_id, request.keyword)
    else:
        await session_manager.publish_event(session, ExecutionEvent(
            execution_id=execution_id,
            status=STATUS_SUCCESS,
            message=f"Keyword {request.keyword} executed successfully"
        ).model_dump())

        return ExecutionResponse(
            execution_id=execution_id,
            status=STATUS_SUCCESS,
            data={KEY_RESULT: result} if not isinstance(result, dict) else result
        )

    finally:
        session.request_template_overrides.clear()
        for dir_path in request_temp_dirs:
            try:
                shutil.rmtree(dir_path, ignore_errors=True)
            except OSError as e:
                internal_logger.warning(
                    "Failed to remove request template directory %s: %s", dir_path, e
                )


def _publish_template(session: Session, name: str, path: str, raw: bytes) -> None:
    payload = {"data": base64.b64encode(raw).decode("ascii")}
    _write_bytes_to_path(path, raw)
    session.inline_templates[name] = path
    session.template_payloads[name] = payload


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
    async with _leased_session(session_id) as session:
        try:
            raw = _decode_template_base64(body.image_base64)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"{MSG_INVALID_BASE64_IMAGE} {e}") from e
        base_dir = session.group._session_dir
        os.makedirs(base_dir, exist_ok=True)
        try:
            safe_stem = _safe_template_filename(body.name)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        path = os.path.join(base_dir, f"{safe_stem}{TEMPLATE_EXT_PNG}")
        async with session.group.template_lock:
            await _finish_before_release(asyncio.to_thread(_publish_template, session, body.name, path, raw))
            for member in _sharing(session):
                member.inline_templates[body.name] = path
                member.template_payloads[body.name] = session.template_payloads[body.name]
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
    try:
        modules, elements = _read_session_modules(body.modules_csv or "", body.elements_csv)
    except OpticsError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    async with _leased_session(session_id) as session:
        if isinstance(session.elements, ElementData):
            session.elements.elements.update(elements.elements)
        if body.modules_csv is not None:
            for member in _sharing(session):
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
    async with _leased_session(session_id) as session:
        try:
            rules = parse_popup_rules(body.popup_rules)
            for member in _sharing(session):
                member.config.popup_rules = rules
        except OpticsError as e:
            raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
        return {"popup_rules": len(rules)}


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
    async with _leased_session(session_id) as session:
        _refuse_devices_call(session)
        driver = session.driver.active_instance if session.driver else None
        update = getattr(driver, "update_appium_settings", None)
        if update is None:
            raise HTTPException(status_code=400, detail="The session's driver cannot change Appium settings.")
        try:
            await _finish_before_release(asyncio.to_thread(session.on_device, update, body.settings))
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
    try:
        api_data = _parse_api_data_to_model(body)
    except ValueError as e:
        raise HTTPException(
            status_code=400,
            detail=f"{MSG_INVALID_API_DATA} {e}",
        ) from e
    async with _leased_session(session_id) as session:
        for member in _sharing(session):
            member.apis = api_data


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
    async with _leased_session(session_id) as session:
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

class SessionStream(Response):
    """Track a subscriber independently of the worker executing driver commands."""

    media_type = "text/event-stream"

    def __init__(self, session_id: str, events: Callable):
        super().__init__()
        self.session_id = session_id
        self.events = events

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        sid = self.session_id
        await _require_caller(sid)
        session = session_manager.get_session(sid)
        if session is not None:
            _refuse_devices_call(session)
        shared = session_manager.shared
        if session_manager.is_local(sid):
            shared = None
        token = uuid.uuid4().hex
        response = EventSourceResponse(self.events(sid, token))
        if shared is None:
            if not session_manager.is_open(sid):
                raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
            await response(scope, receive, send)
            return

        store = shared.store
        try:
            await _finish_before_release(asyncio.to_thread(store.open_stream, sid, token))
            async with create_task_group() as group:
                group.start_soon(self._renew, store, token, group.cancel_scope)
                await response(scope, receive, send)
                group.cancel_scope.cancel()
        finally:
            with CancelScope(shield=True):
                await asyncio.to_thread(store.close_stream, token)

    @staticmethod
    async def _renew(store: SessionStore, token: str, scope: CancelScope):
        while True:
            await asyncio.sleep(store.lease_s / 3)
            if not await asyncio.to_thread(store.renew_stream, token):
                scope.cancel()
                return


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
    return SessionStream(session_id, event_generator)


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
    interval_seconds = max(0.5, interval_ms / 1000.0)
    # Report a pinned or unreachable driver before sending the SSE response headers.
    async with _leased_session(session_id) as session:
        _refuse_devices_call(session)
        return SessionStream(
            session.session_id, lambda sid, _: workspace_generator(sid, interval_seconds, include_source, filter_config)
        )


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
        source = await asyncio.to_thread(session.on_device, verifier.capture_pagesource)
        page_source = source.get("page_source") if isinstance(source, dict) else source
        if not isinstance(page_source, str) or not page_source:
            return ""
        return mask_secrets(page_source)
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
        if isinstance(session.elements, ElementData):
            use_secrets(session.elements.secrets)
        verifier = session.optics.build(Verifier)

        # Capture one frame and derive both the returned image and the element bounds
        # from it, so bounds are scaled to the exact screenshot pixel space the client
        # renders (see Verifier._collect_interactive_elements).
        screenshot_np = await asyncio.to_thread(session.on_device, verifier._safe_capture_screenshot_np)
        elements = await asyncio.to_thread(
            session.on_device, verifier._collect_interactive_elements, filter_config, screenshot_np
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
            workspace_data[KEY_SOURCE] = await _capture_source_safe(session, verifier)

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
    session_id: str,
    interval_seconds: float,
    include_source: bool = False,
    filter_config: Optional[List[str]] = None
):
    """
    Generator for streaming workspace updates with change detection.
    Only emits when workspace data actually changes.
    """
    last_heartbeat = asyncio.get_event_loop().time()
    last_sent_hash = None

    while True:
        try:
            async with _leased_session(session_id) as session:
                workspace_data = await _finish_before_release(_gather_workspace_data(session, include_source, filter_config))
                current_hash = _compute_workspace_hash(workspace_data)
                session.workspace_hash = current_hash

            now = asyncio.get_running_loop().time()
            if current_hash != last_sent_hash:
                last_sent_hash = current_hash
                yield {KEY_DATA: json.dumps(workspace_data)}
                last_heartbeat = now
            elif now - last_heartbeat >= STREAM_HEARTBEAT_S:
                yield {KEY_DATA: json.dumps({KEY_TYPE: WORKSPACE_TYPE_HEARTBEAT, KEY_TIMESTAMP: now})}
                last_heartbeat = now
        except Exception as exc:
            if isinstance(exc, HTTPException) and exc.status_code == 404:
                return
            internal_logger.error("Error in workspace stream for session %s: %s", session_id, exc)
            yield {KEY_DATA: json.dumps({
                KEY_TYPE: WORKSPACE_TYPE_ERROR, KEY_MESSAGE: plain(exc), KEY_SCREENSHOT: "",
                KEY_ELEMENTS: [], KEY_SCREENSHOT_FAILED: True,
            })}
        await asyncio.sleep(interval_seconds)


async def _next_stream_event(sid: str, token: str) -> dict | None:
    shared = session_manager.shared
    session = session_manager.get_session(sid)
    if shared is None or (session is not None and not session.persisted):
        session = session_manager.get_session(sid)
        if session is None:
            raise TransferError(404, SESSION_NOT_FOUND)
        try:
            async with asyncio.timeout(STREAM_HEARTBEAT_S):
                return await session.event_queue.get()
        except TimeoutError:
            return None

    loop = asyncio.get_running_loop()
    deadline = loop.time() + STREAM_HEARTBEAT_S
    while loop.time() < deadline:
        event = await asyncio.to_thread(shared.store.reserve_event, sid, token)
        if event is not None:
            return event
        await asyncio.sleep(0.1)
    return None


async def event_generator(sid: str, token: str):
    """Acknowledge a reservation when the SSE sender resumes this iterator after sending."""
    shared = session_manager.shared
    if session_manager.is_local(sid):
        shared = None
    while True:
        try:
            event = await _next_stream_event(sid, token)
        except TransferError:
            return
        except Exception as exc:
            internal_logger.error("Error in execution stream for session %s: %s", sid, exc)
            yield {KEY_DATA: json.dumps(ExecutionEvent(execution_id="unknown", status="ERROR",
                                                      message="Could not read execution events").model_dump())}
            return
        if event is None:
            heartbeat = ExecutionEvent(execution_id=EXECUTION_ID_HEARTBEAT, status=STATUS_HEARTBEAT,
                                       message="No new event, sending heartbeat")
            yield {KEY_DATA: heartbeat.model_dump_json()}
            continue
        yield {KEY_DATA: json.dumps(event)}
        if shared:
            await _finish_before_release(asyncio.to_thread(shared.store.acknowledge_event, sid, token))


_STOP_DRAIN_TIMEOUT_S = 2.0


async def _acquire_locks_for_stop(
    part: Session, deadline: float, acquired: list[asyncio.Lock]
) -> None:
    """Wait briefly for active keyword and locator calls to drain before teardown, in consistent lock order."""
    for lock in (part.request_lock, part.keyword_lock):
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait_for(lock.acquire(), timeout=remaining)
        except asyncio.TimeoutError:
            internal_logger.warning(
                "Session %s still had an operation in flight after %.1fs; terminating it anyway",
                part.session_id,
                _STOP_DRAIN_TIMEOUT_S,
            )
            break
        acquired.append(lock)


@app.delete(
    "/v1/sessions/{session_id}/stop",
    response_model=TerminationResponse,
    responses={
        404: {"description": SESSION_NOT_FOUND},
        502: {"description": "Backend termination could not be confirmed. Retry stop."},
    },
)
async def delete_session(session_id: str):
    """
    Cancel any in-flight keyword, then terminate the session and its driver once.
    """
    await _require_caller(session_id)
    session = session_manager.get_session(session_id)
    started = session.group.session_id if session is not None else session_id
    acquired_locks: list[asyncio.Lock] = []
    if session_manager.is_local(session_id):
        parts = list(session.devices.values()) or [session]
        for part in [session, *session.devices.values()]:
            part.cancel_event.set()
        deadline = asyncio.get_running_loop().time() + _STOP_DRAIN_TIMEOUT_S
        for part in parts:
            await _acquire_locks_for_stop(part, deadline, acquired_locks)
    try:
        stopped = await _finish_before_release(session_manager.stop(session_id))
    except OpticsError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.to_payload(include_status=True)) from exc
    finally:
        for lock in reversed(acquired_locks):
            lock.release()
    if not stopped:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    with _owners_lock:
        if session_manager.get_session(started) is None:
            _session_owners.pop(started, None)
    internal_logger.info(f"Terminated session: {session_id}")
    return TerminationResponse()


def _transfer_store() -> SessionStore:
    if session_manager.shared is None:
        raise TransferError(409, "Start optics serve to use session handoff.")
    return session_manager.shared.store


def _transfer_key() -> bytes:
    key = os.environ.get(ENV_TRANSFER_KEY, "").encode()
    if (not api_token() and current_caller() is None) or not key:
        raise TransferError(403, "Cross-store transfers require bearer authentication and OPTICS_SESSION_TRANSFER_KEY.")
    return key


@app.get("/v1/sessions/store")
async def session_store_info():
    """Identify the destination for a cross-store handoff."""
    return {"store_id": _transfer_store().store_id}


@app.post("/v1/sessions/{session_id}/export", response_model=ExportedSession, responses={404: {"description": SESSION_NOT_FOUND}})
async def export_session(session_id: str, response: Response):
    """Snapshot an idle session. Its source still owns the session until migrate succeeds."""
    _transfer_key()
    await _require_caller(session_id)
    store = _transfer_store()
    local = session_manager.get_session(session_id)
    if local is not None and (local.group.devices or local is not local.group):
        exc = OpticsError(Code.E0110, message="A session with a devices block stays on its original worker.")
        raise HTTPException(status_code=exc.status_code, detail=exc.to_payload(include_status=True)) from exc
    snapshot = await asyncio.to_thread(store.export, session_id)
    binding = snapshot.state.driver
    if binding and (binding.endpoint or "").startswith(LOCAL_ENDPOINT_PREFIX):
        async with _leased_session(session_id):
            # Taking the lease verifies the local binding. Releasing it checkpoints the
            # fingerprint under the current transfer key before the idle snapshot is read.
            pass
        snapshot = await asyncio.to_thread(store.export, session_id)
    response.headers["Cache-Control"] = "no-store"
    return ExportedSession(snapshot=snapshot, digest=await asyncio.to_thread(snapshot.digest))


@app.post("/v1/sessions/{session_id}/migrate", responses={
    404: {"description": SESSION_NOT_FOUND},
    409: {"description": "The session is busy or its snapshot changed"},
})
async def migrate_session(session_id: str, response: Response, move: MoveSession | None = None):
    """Detach within the store, or release an exported snapshot to one destination store."""
    await _require_caller(session_id)
    key = _transfer_key() if move else b""
    release = await _finish_before_release(session_manager.detach(session_id, move, key))
    response.headers["Cache-Control"] = "no-store"
    return release or {"session_id": session_id, "status": "detached"}


@app.post("/v1/sessions/import", response_model=SessionResponse, responses={
    403: {"description": "The transfer could not be verified"},
    404: {"description": SESSION_NOT_FOUND},
    409: {"description": "The session is busy or the transfer already ended"},
    429: {"description": "The caller has reached the destination's session limit"},
    500: {"description": "The destination's session limit is misconfigured"},
    502: {"description": "The driver could not be reached. Retry import."},
})
async def import_session(transfer: SessionTransfer, response: Response):
    """Verify the release, then use the same strict attachment as a load-balanced request."""
    store = _transfer_store()
    await asyncio.to_thread(transfer.verify, _transfer_key(), store.store_id)
    if _REST_REQUEST.get() and transfer.snapshot.recipe.get("rest_caller") != current_caller():
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)
    await asyncio.to_thread(store.accept, transfer, _caller_limit() if _REST_REQUEST.get() else None)
    sid = str(transfer.snapshot.session_id)
    async with _leased_session(sid, verify_driver=True) as session:
        driver = session.driver.active_instance
        driver_id = driver.get_driver_session_id()
    response.headers["Cache-Control"] = "no-store"
    return SessionResponse(session_id=sid, driver_id=driver_id, status="active")

@asynccontextmanager
async def _step_session(session_id: str):
    """Lease the session while a locator check reads or changes its screen."""
    async with _leased_session(session_id) as session:
        _refuse_devices_call(session)
        yield session


app.include_router(locator_routes.router(_step_session, _sharing, _finish_before_release))
