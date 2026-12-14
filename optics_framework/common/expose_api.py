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
import wave
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Literal, Optional, Dict, Any, List, cast, Callable, Tuple
from fastapi import FastAPI, HTTPException, Query, Body, Depends, Request, Response
from fastapi import status
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_serializer
from sse_starlette.sse import EventSourceResponse
from optics_framework.common.session_manager import SessionManager, SessionParts, Session, SessionLimitReached
from optics_framework.common.session_store import store_from_env
from optics_framework.common.models import ApiData, ElementData, ModuleData, parse_popup_rules
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.execution import KeywordParams, run_keyword_method
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common.logging_config import (
    holding_logs_for_secret, internal_logger, mask_secrets, reconfigure_logging, redact_secret_values, use_secrets,
)
from optics_framework.common import session_owners
from optics_framework.common.http_guard import add_http_guards, api_token, current_caller
from optics_framework.common.server_metrics import add_metrics, observe_keyword
from optics_framework.common.server_ops import ServerState, add_probes, max_sessions, session_limit_reached
from optics_framework.common.image_decode import image_size
from optics_framework.common import locator_routes, sound_match
from optics_framework.common.audio_recorder import LAG_S, Clip
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.config_handler import DependencyConfig, config_from, env_names
from optics_framework.common.caller_policy import (
    refuse_local_capabilities,
    refuse_private_capabilities,
    refuse_remote_endpoint,
    refuse_tn3270_remote_target,
)
from optics_framework.common.runner.data_reader import csv_rows, elements_from_rows, modules_from_rows
from optics_framework.common.runner.keyword_register import keyword_not_found
from optics_framework.common.runner.step_params import public_params, split_store_as_params
from optics_framework.common import utils
from optics_framework.common.utils import encode_numpy_to_base64, env_number, redact_url
from optics_framework.engines.drivers.playwright_profile import PROFILE_MOVED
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
    session_owners.max_sessions_per_caller()  # a bad limit stops optics serve at start, not at its first session start
    session_manager.limit = max_sessions()
    store = store_from_env()
    if store is not None:
        session_manager.share(store, _rebuild_session)
        internal_logger.info("Sharing sessions through %s as server %s.", store.path, session_manager.server_id)
    try:
        yield
    finally:
        # a launch keeps running in its thread after its request is cancelled, so its driver opens late
        await asyncio.gather(*_launches, return_exceptions=True)
        await asyncio.to_thread(session_manager.terminate_all)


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
_KEYWORD_RESPONSES: Dict[int | str, Dict[str, Any]] = {
    400: {"description": MSG_INVALID_KEYWORD_REQUEST},
    404: {"description": SESSION_NOT_FOUND},
    500: {"description": MSG_KEYWORD_FAILED},
}
MSG_INVALID_API_DATA = "Invalid api_data:"
MSG_SESSION_CREATION_FAILED = "Session creation failed:"
MSG_EXECUTION_FAILED = "Execution failed:"
MSG_INVALID_BASE64_IMAGE = "Invalid base64 image data:"

# --- Execution / request ---
MODE_KEYWORD = "keyword"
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
KEY_AUDIO_SOURCES = "audio_sources"
KEY_SPEECH_TO_TEXT = "speech_to_text"
KEY_TEXT_TO_SPEECH = "text_to_speech"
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
RECORDING_EXT = ".wav"
MAX_RECORDING_S = 60
MIN_RECORDING_RATE, MAX_RECORDING_RATE = 4000, 192000
# As base64 in JSON, this is below the size of a request body that the server takes.
MAX_RECORDING_BYTES = 7 * 1024 * 1024
MAX_RECORDINGS = 32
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


class RecordingUpload(BaseModel):
    """A recording for Speak to play or for Assert Sound to find: a 16-bit WAV file, in base64, by a name that ends in .wav."""

    name: str
    audio_base64: str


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


_LOCAL_ONLY_DRIVER_ERRORS: dict[str, str] = {
    "usb_screenshot": "usb_screenshot: a remote session cannot read a device attached to the server",
    "host_sound": "host_sound: a remote session cannot record through the sound inputs of the server",
    "chrome": "chrome: a remote session cannot drive the browser signed in on the server",
}
# A remote caller picks how a speech engine hears or speaks; where it reads from (a url, a key, a model file) is the server's.
# A larger model takes gigabytes of the server's disk and memory, so the server's owner allows it, not a caller.
ENV_REMOTE_WHISPER_MODELS, REMOTE_WHISPER_MODELS = "OPTICS_REMOTE_WHISPER_MODELS", "tiny base small"
_SPEECH_SETTINGS = {"faster_whisper": {"model", "language"}, "speech_server": {"model", "language"}, "system_voice": {"voice"}, "kokoro": {"voice", "language"}}


def _refuse_speech_sources(name: str, url: str | None, capabilities: dict[str, Any]) -> None:
    settings = _SPEECH_SETTINGS.get(name)
    if settings is not None and (url or capabilities.keys() - settings):
        raise OpticsError(Code.E0501, f"{name}: a remote session sets only {', '.join(sorted(settings))}; the server sets the rest")
    allowed = os.environ.get(ENV_REMOTE_WHISPER_MODELS, REMOTE_WHISPER_MODELS).replace(",", " ").split()
    model = capabilities.get("model")
    if name == "faster_whisper" and model is not None and model not in allowed:
        raise OpticsError(Code.E0501, f"faster_whisper: a remote session uses one of the models {', '.join(allowed)}; {ENV_REMOTE_WHISPER_MODELS} on the server allows more")


_RUN_LOCALLY_HINT = "Run this locally: optics execute, or optics mcp, on the machine with the browser or device."


def _refuse_remote_media_or_browser(name: str, url: str | None, capabilities: dict[str, Any]) -> None:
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
    if name == "playwright" and "profile" in capabilities:
        # The chrome driver that replaced it drives the server owner's signed-in browser, so it is local only too.
        raise OpticsError(Code.E0501, PROFILE_MOVED, hint=_RUN_LOCALLY_HINT)


def _refuse_remote_host_access(name: str, url: str | None, capabilities: dict[str, Any], enabled: bool) -> None:
    if name == "ble":
        _refuse_unknown_dongle(capabilities, enabled)
    if enabled and name in _LOCAL_ONLY_DRIVER_ERRORS:
        raise OpticsError(Code.E0501, _LOCAL_ONLY_DRIVER_ERRORS[name], hint=_RUN_LOCALLY_HINT)
    _refuse_speech_sources(name, url, capabilities)
    _refuse_remote_media_or_browser(name, url, capabilities)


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
    _refuse_remote_host_access(name, url, capabilities, enabled)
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
SOURCE_KINDS = (
    KEY_DRIVER_SOURCES, KEY_ELEMENTS_SOURCES, KEY_TEXT_DETECTION, KEY_IMAGE_DETECTION, KEY_AUDIO_SOURCES,
    KEY_SPEECH_TO_TEXT, KEY_TEXT_TO_SPEECH,
)


class DeviceSources(BaseModel):
    """One device of a start call's ``devices`` block: its own sources, as a config.yaml entry lists them, and its values."""
    model_config = ConfigDict(extra="forbid")

    driver_sources: _SourceList
    elements_sources: Optional[_SourceList] = None
    text_detection: Optional[_SourceList] = None
    image_detection: Optional[_SourceList] = None
    audio_sources: Optional[_SourceList] = None
    speech_to_text: Optional[_SourceList] = None
    text_to_speech: Optional[_SourceList] = None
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
    audio_sources: List[str | Dict[str, Any]] = []
    audio_buffer_s: Optional[float] = None
    speech_to_text: List[str | Dict[str, Any]] = []
    text_to_speech: List[str | Dict[str, Any]] = []
    speech_match: Optional[Literal["near", "exact"]] = None
    speech_audio_to_llm: Optional[bool] = None
    image_detection: List[str | Dict[str, Any]] = []
    ai_self_heal: Optional[bool] = None
    llm_provider: Optional[str] = None
    llm_model: Optional[str] = None
    project_path: Optional[str] = None
    appium_url: Optional[str] = None
    appium_config: Optional[Dict[str, Any]] = None
    strict_element_match: Optional[bool] = None
    ocr_while_waiting: Optional[bool] = None
    fallbacks_while_waiting: Optional[bool] = None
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
        audio = [self._normalize_item(i) for i in (self.audio_sources or [])]
        return {
            KEY_AUDIO_SOURCES: audio,
            KEY_SPEECH_TO_TEXT: [self._normalize_item(i) for i in self.speech_to_text],
            KEY_TEXT_TO_SPEECH: [self._normalize_item(i) for i in self.text_to_speech],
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


def _has_audio_source(config: SessionConfig) -> bool:
    # A device with no audio_sources of its own has those of the session.
    own = [device.audio_sources for device in config.devices.values()] or [None]
    items = [item for sources in own for item in (config.audio_sources if sources is None else sources)]
    return any(source.enabled for item in items for source in config._normalize_item(item).values())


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
    # A session that names an LLM, or that hears the device, has it without self-heal too: Assert Speech Means asks it.
    if not enabled and not (config.llm_provider or (env_provider and _has_audio_source(config))):
        return False, []
    provider = config.llm_provider or env_provider or DEFAULT_LLM_PROVIDER
    model = config.llm_model or env_model
    capabilities = {"model": model} if model else {}
    llm_models = [{provider: DependencyConfig(enabled=True, capabilities=capabilities)}]
    return enabled, llm_models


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


def _http_error(error: OpticsError) -> HTTPException:
    return HTTPException(status_code=error.status_code, detail=error.to_payload(include_status=True))


@contextmanager
def _as_http() -> Iterator[None]:
    try:
        yield
    except OpticsError as e:
        raise _http_error(e) from e


def _require_session(session_id: str) -> Session:
    """The session, unless it does not exist or another caller started it: to a caller, both answer 404."""
    session = session_manager.get_session(session_id)
    if session is None or session_owners.owner_of(session.group.session_id) != current_caller():
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)  # NOSONAR routes declare 404 via _KEYWORD_RESPONSES
    return session


@asynccontextmanager
async def _step_session(session_id: str):
    """The session a step may run on, held for the request: it exists and is not the ID of a start call with devices."""
    async with _holding(session_id) as session:
        with _as_http():
            _one_device(session)
        yield session


async def _streamed_session(session_id: str) -> Session:
    """The session a stream reads, checked as a step's; the stream does not hold it, so other requests still run."""
    async with _step_session(session_id) as session:
        return session


# optics mcp says its own tool in place of this route when it passes the refusal on.
STOP_SESSION_WITH = "DELETE /v1/sessions/{session_id}/stop"


def _session_is_live(session_id: str) -> bool:
    return session_manager.get_session(session_id) is not None


async def _abandon_start(creating: asyncio.Future, caller: Optional[str], counted: bool) -> None:
    """End the session a start opens after its request is gone, then give the caller's place back."""
    try:
        late = (await asyncio.gather(creating, return_exceptions=True))[0]
        if isinstance(late, str):
            await asyncio.to_thread(session_manager.terminate_session, late)
    finally:
        if counted:
            session_owners.settle(caller, None)


def _session_parts(config: SessionConfig) -> Tuple[SessionParts, Dict[str, List[Dict[str, DependencyConfig]]]]:
    """What a session is built from, with every check a remote caller's request goes through.

    A server that takes up a session another server started rebuilds it from the same request
    through this, so the stored request is trusted no more than it was when it arrived.
    """
    # Normalize incoming session config (supports deprecated string lists and new dict format)
    normalized = config.normalize_sources()
    ai_self_heal, llm_models = _resolve_self_heal_settings(config)
    if config.project_path and not server_reads_allowed:
        raise OpticsError(Code.E0501, "project_path names a server folder; upload templates with POST /v1/sessions/{session_id}/templates instead")
    session_config = config_from({
        "remote_caller": not server_reads_allowed,
        "driver_sources": normalized.get(KEY_DRIVER_SOURCES, []),
        "elements_sources": normalized.get(KEY_ELEMENTS_SOURCES, []),
        "text_detection": normalized.get(KEY_TEXT_DETECTION, []),
        "image_detection": normalized.get(KEY_IMAGE_DETECTION, []),
        "llm_models": llm_models,
        "audio_sources": normalized.get(KEY_AUDIO_SOURCES, []),
        **({"audio_buffer_s": config.audio_buffer_s} if config.audio_buffer_s is not None else {}),
        "speech_to_text": normalized[KEY_SPEECH_TO_TEXT],
        "text_to_speech": normalized[KEY_TEXT_TO_SPEECH],
        **({"speech_match": config.speech_match} if config.speech_match is not None else {}),
        **({"speech_audio_to_llm": config.speech_audio_to_llm} if config.speech_audio_to_llm is not None else {}),
        "ai_self_heal": ai_self_heal,
        "project_path": config.project_path,
        "log_level": LOG_LEVEL_DEBUG,
        "save_captures": False,  # do not save screenshots or pagesource when using `optics serve`
        "strict_element_match": bool(config.strict_element_match),
        "ocr_while_waiting": config.ocr_while_waiting is not False,
        "fallbacks_while_waiting": config.fallbacks_while_waiting is not False,
        "popup_rules": parse_popup_rules(config.popup_rules),
        "permissions": config.permissions,
        "devices": config.device_entries(),
    })
    templates = discover_templates(config.project_path) if config.project_path else None
    apis = _session_apis(config)
    modules, elements = _read_session_modules(config.modules_csv, config.elements_csv)
    return SessionParts(session_config, modules, elements, apis, templates), normalized


def _rebuild_session(session_id: str, recipe: Dict[str, Any]) -> SessionParts:
    """The parts of a session another server started, rebuilt from its stored start request; it keeps its caller."""
    parts = _session_parts(SessionConfig(**recipe["request"]))[0]
    session_owners.adopt(session_id, recipe["caller"])
    return parts


def _stored_owner() -> Dict[str, Any]:
    """Who a session in the store belongs to: the caller, and whether a token let it in.

    Servers that share a store can differ in their tokens: a caller let in without one never takes up
    a session that a caller with a token started, even when neither has a name."""
    caller = current_caller()
    return {"caller": caller, "authenticated": caller is not None or bool(api_token())}


def _stored_for_caller(session_id: str) -> bool:
    """Whether the session, here or in the shared store, belongs to the caller: a caller never takes up another's."""
    local = session_manager.get_session(session_id)
    if local is not None:
        return session_owners.owner_of(local.group.session_id) == current_caller()
    shared = session_manager.shared
    recipe = shared.store.recipe(session_id) if shared is not None else None
    return recipe is None or all(recipe.get(key) == value for key, value in _stored_owner().items())


@asynccontextmanager
async def _holding(session_id: str):
    """The caller's session, held for one request: with a shared store, no other server runs a step of it meanwhile."""
    shared = session_manager.shared is not None
    if shared:
        await _take_for_caller(session_id)
    answered = False
    try:
        yield _require_session(session_id)
        answered = True
    finally:
        if shared:
            await _give_back(session_id, answered)


async def _give_back(session_id: str, answered: bool) -> None:
    """Let go of the request's hold; a change the store refused fails a request that would otherwise succeed."""
    try:
        await session_manager.give_back(session_id)
    except OpticsError as e:
        if answered:
            raise _http_error(e) from e
        internal_logger.warning("Session %s: %s", session_id, e)


async def _take_for_caller(session_id: str) -> None:
    """Hold the caller's session for this request, taking it up from the store when another server served it last."""
    if not await asyncio.to_thread(_stored_for_caller, session_id):
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)  # NOSONAR routes declare 404 via _KEYWORD_RESPONSES
    with _as_http():
        session = await session_manager.take(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=SESSION_NOT_FOUND)  # NOSONAR routes declare 404 via _KEYWORD_RESPONSES


async def _end_after(launch: Optional[asyncio.Future], session_id: str) -> None:
    """End the session when its launch is over: a launch that a cancelled request left running opens the driver late."""
    if launch:
        await asyncio.gather(launch, return_exceptions=True)
    try:
        await asyncio.to_thread(session_manager.terminate_session, session_id)
    finally:
        session_owners.release(session_id)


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


def _reserve_session_place(caller: Optional[str]) -> None:
    try:
        refused = session_owners.reserve(caller, _session_is_live, STOP_SESSION_WITH)
    except OpticsError as e:
        internal_logger.error("Refusing a session start: %s", e)
        raise HTTPException(status_code=500, detail="The server's session limit is misconfigured") from e
    if refused:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=refused)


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
        # The checks resolve driver hosts, so they run off the event loop.
        parts, normalized = await asyncio.to_thread(_session_parts, config)
        session_config = parts.config
        devices = await asyncio.to_thread(config.device_entries)
        caller = current_caller()
        # optics mcp over stdio serves one local client, so it has no limit; every other server counts its sessions.
        counted = not server_reads_allowed
        if counted:
            _reserve_session_place(caller)
        creating = asyncio.ensure_future(asyncio.to_thread(
            session_manager.create_session,
            session_config,
            test_cases=None,
            modules=parts.modules,
            elements=parts.elements,
            apis=parts.apis,
            templates=parts.templates,
            devices=list(devices),
            left_after_s=client_idle_s,
            recipe={"request": config.model_dump(mode="json"), **_stored_owner()},
        ))
        try:
            session_id = await asyncio.shield(creating)
        except BaseException:
            # A cancelled request leaves the thread opening the session, so its place stays taken until that ends.
            await asyncio.shield(asyncio.ensure_future(_abandon_start(creating, caller, counted)))
            raise
        # Owned before the launch below, which runs as this caller.
        if counted:
            session_owners.settle(caller, session_id)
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
            launch.add_done_callback(_launches.discard)
            return await asyncio.shield(launch)
        except BaseException:
            # The caller never gets this id, so nothing else can end the session.
            await asyncio.shield(asyncio.ensure_future(_end_after(launch, session_id)))
            raise
    except HTTPException:
        raise
    except SessionLimitReached as e:
        raise session_limit_reached(e.limit) from e
    except OpticsError as e:
        internal_logger.error(f"Failed to create session: {e}")
        raise _http_error(e) from e
    except Exception as e:
        internal_logger.error(f"Failed to create session: {e}")
        raise HTTPException(status_code=500, detail=f"{MSG_SESSION_CREATION_FAILED} {plain(e)}") from e


def _decode_base64(value: str) -> bytes:
    """Decode raw base64 or a data URL (data:...;base64,...)."""
    s = value.strip()
    if s.startswith(DATA_URL_PREFIX):
        idx = s.find(BASE64_SEPARATOR)
        if idx != -1:
            s = s[idx + len(BASE64_SEPARATOR):]
    return base64.b64decode(s)


def _decode_template_base64(value: str) -> bytes:
    """Decode base64 image bytes; supports raw base64 or data URL (data:...;base64,...)."""
    data = _decode_base64(value)
    image_size(data)
    return data


def _decode_recording(body: RecordingUpload) -> bytes:
    """The bytes of an uploaded recording; ValueError unless it is a 16-bit WAV file inside the size and length limits."""
    if not body.name.lower().endswith(RECORDING_EXT):
        raise ValueError(f"The name of a recording ends in {RECORDING_EXT}: Speak plays a value with that ending as a recording")
    if len(body.audio_base64) > MAX_RECORDING_BYTES * 4 // 3 + len(DATA_URL_PREFIX) + 64:
        raise ValueError(f"A recording is at most {MAX_RECORDING_BYTES // 2**20} MiB")
    data = _decode_base64(body.audio_base64)
    try:
        with wave.open(io.BytesIO(data), "rb") as file:
            width, rate, frames, channels = file.getsampwidth(), file.getframerate(), file.getnframes(), file.getnchannels()
            whole = len(file.readframes(frames)) == frames * width * channels
    except (wave.Error, EOFError) as e:
        raise ValueError("The recording is not a WAV file") from e
    if width != 2 or not whole or not MIN_RECORDING_RATE <= rate <= MAX_RECORDING_RATE:
        raise ValueError(f"A recording is a whole 16-bit WAV file at a rate from {MIN_RECORDING_RATE} to {MAX_RECORDING_RATE} Hz")
    if not frames or frames / rate > MAX_RECORDING_S:
        raise ValueError(f"A recording is from 0 to {MAX_RECORDING_S} s long, and this one is {frames / rate:.1f} s")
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


def _raw_places(method: Callable[..., Any]) -> set[int | str]:
    """The params a keyword reads as written: their positions, and their names for a params map."""
    raw = utils.raw_param_indices(method)
    return raw | {utils.STORE_AS} | {name for place, name in enumerate(inspect.signature(method).parameters) if place in raw}


def _held(elements: ElementData, value: str | List[str]) -> str | List[str]:
    found = utils.with_known_values(elements, value if isinstance(value, list) else [value])
    return found if isinstance(value, list) or len(found) != 1 else found[0]


def _with_held_values(session: Session, method: Callable[..., Any], params: KeywordParams) -> KeywordParams:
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
        raise _http_error(e) from e
    raise HTTPException(status_code=500, detail=f"{MSG_EXECUTION_FAILED} {plain(e)}") from e


@app.post(
    "/v1/sessions/{session_id}/action",
    responses=_KEYWORD_RESPONSES,
)
async def execute_keyword(session_id: str, request: ExecuteRequest):
    """
    Execute a keyword in the specified session.
    Supports both positional and named parameters with fallback support.
    A ``${name}`` the session holds is replaced by its value; any other ``${...}`` is sent as written.
    Optional template_images: names to base64 image data for vision-based keywords.
    Returns execution status and result.
    """
    async with _holding(session_id) as session:
        return await _execute_in(session, request)


async def _execute_in(session: Session, request: ExecuteRequest) -> ExecutionResponse:
    if request.mode != MODE_KEYWORD or not request.keyword:
        raise HTTPException(status_code=400, detail=MSG_ONLY_KEYWORD_MODE_SUPPORTED)  # NOSONAR delete_session turns this into a 500
    if isinstance(session.elements, ElementData):
        use_secrets(session.elements.secrets)

    execution_id = str(uuid.uuid4())
    request_temp_dirs = await _setup_request_template_overrides(session, request.template_images)

    try:
        await session.event_queue.put(ExecutionEvent(
            execution_id=execution_id,
            status=STATUS_RUNNING,
            message=f"Starting keyword: {request.keyword}"
        ).model_dump())

        _one_device(session)
        heals = HealRecord()
        keywords = build_keywords(session, popups=PopupRun(), heals=heals)

        keyword_slug = "_".join(request.keyword.split()).lower()
        method = keywords.keyword_map.get(keyword_slug)

        if not method:
            raise keyword_not_found(request.keyword, keywords.keyword_map)
        params, store_as = split_store_as_params(request.params)
        async with session.request_lock:  # a request reads the values that the request before it stored
            params = _with_held_values(session, method, params)
            _reject_server_env_read(keyword_slug, params)
            with observe_keyword(keyword_slug), holding_logs_for_secret(store_as):
                result = await run_keyword_method(session, request.keyword, method, params, heals)
                if store_as is not None:
                    utils.store_result(session.elements, store_as, result)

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
    async with _holding(session_id) as session:
        try:
            raw = _decode_template_base64(body.image_base64)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"{MSG_INVALID_BASE64_IMAGE} {e}") from e
        return await _keep_upload(session, body.name, raw, TEMPLATE_EXT_PNG)


async def _keep_upload(session: Session, name: str, raw: bytes, extension: str) -> Dict[str, str]:
    """Keep an uploaded file in the folder of the start call, which stays until the last of its devices ends, under ``name``."""
    try:
        safe_stem = _safe_template_filename(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    base_dir = session.group._session_dir
    os.makedirs(base_dir, exist_ok=True)
    path = os.path.join(base_dir, f"{safe_stem}{extension}")
    await asyncio.to_thread(_write_bytes_to_path, path, raw)
    for sharing in _sharing(session):
        sharing.inline_templates[name] = path
    return {"name": name, "status": STATUS_OK}


@app.post(
    "/v1/sessions/{session_id}/recordings",
    responses={
        400: {"description": "Not a 16-bit WAV file, too large or too long, an unsafe name, or more recordings than a session keeps"},
        404: {"description": SESSION_NOT_FOUND},
    },
)
async def upload_recording(session_id: str, body: RecordingUpload):
    """
    Upload a recording for the session: Speak plays it and Assert Sound finds it by its name.
    A recording is a 16-bit WAV file of at most 60 s and 7 MiB, and a session keeps at most 32. Overwrites a recording of the same name.
    """
    async with _holding(session_id) as session:
        try:
            raw = _decode_recording(body)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        held = {name for name, path in session.group.inline_templates.items() if path.endswith(RECORDING_EXT)}
        if body.name not in held and len(held) >= MAX_RECORDINGS:
            raise HTTPException(status_code=400, detail=f"A session keeps at most {MAX_RECORDINGS} recordings; send one under a name that it has")
        return await _keep_upload(session, body.name, raw, RECORDING_EXT)


def _recent_clip(session: Session, last: float) -> Clip:
    audio = session.audio
    if audio is None or audio.recording is None:
        raise OpticsError(Code.E0501, "This session has no audio source that records")
    recorder = audio.recorder
    if last > recorder.buffer_s:
        raise OpticsError(Code.E0403, f"last={last:g} is more than the {recorder.buffer_s:g} seconds that audio_buffer_s keeps")
    end = recorder.clock() - LAG_S
    clip = recorder.clip(end - last, end)
    if not len(clip.samples) or clip.deaf(sound_match.LEVEL_BLOCK_S):
        raise OpticsError(Code.E0109, f"No sound reached the server in the last {last:g} s")
    return clip


@app.get(
    "/v1/sessions/{session_id}/audio",
    response_class=Response,
    responses={
        200: {"content": {"audio/wav": {}}, "description": "The sound as a 16-bit mono WAV file"},
        400: {"description": "The session records no sound, or last is more than audio_buffer_s"},
        404: {"description": SESSION_NOT_FOUND},
        503: {"description": "No sound reached the server in that time"},
    },
)
async def recent_audio(session_id: str, last: Annotated[float, Query(gt=0, le=600, allow_inf_nan=False, description="Seconds of sound, back from now")]):
    """
    The device's sound of the last ``last`` seconds, as a 16-bit mono WAV file.

    ``X-Audio-Gaps`` lists the parts, as seconds from the start of the file, in which no sound reached the server:
    the file holds zeros there, and they are not silence. ``X-Audio-Cut`` is ``true`` when the server holds less than ``last``.
    """
    async with _holding(session_id) as session:
        try:
            clip = await asyncio.to_thread(_recent_clip, session, last)
        except OpticsError as e:
            raise HTTPException(status_code=e.status_code, detail=e.to_payload(include_status=True)) from e
    gaps = ",".join(f"{a - clip.start:.2f}-{b - clip.start:.2f}" for a, b in clip.gaps if round(b - a, 2))
    return Response(clip.wav(), media_type="audio/wav", headers={"X-Audio-Gaps": gaps, "X-Audio-Cut": str(clip.cut).lower()})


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
    async with _holding(session_id) as session:
        sharing = _sharing(session)
        with _as_http():
            modules, elements = _read_session_modules(body.modules_csv or "", body.elements_csv)
            # Through a device where there is one: it refuses a name that a device's values hold.
            store = sharing[-1].elements
            if isinstance(store, ElementData):
                store.elements.update(elements.elements)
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
    async with _holding(session_id) as session:
        with _as_http():
            rules = parse_popup_rules(body.popup_rules)
        for sharing in _sharing(session):
            sharing.config.popup_rules = rules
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
    async with _step_session(session_id) as session:
        driver = session.driver.active_instance if session.driver else None
        update = getattr(driver, "update_appium_settings", None)
        if update is None:
            raise HTTPException(status_code=400, detail="The session's driver cannot change Appium settings.")
        try:
            await asyncio.to_thread(session.on_device, update, body.settings)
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
    async with _holding(session_id) as session:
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
    responses=_KEYWORD_RESPONSES,
)
async def capture_screenshot(session_id: str):
    """
    Capture a screenshot in the specified session.
    Returns the screenshot result.
    """
    return await run_keyword_endpoint(session_id, "capture_screenshot")

@app.get(
    "/v1/sessions/{session_id}/driver-id",
    responses=_KEYWORD_RESPONSES,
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
    async with _holding(session_id) as session:
        elements = session.elements
        return {"variables": elements.elements if isinstance(elements, ElementData) else {}}

@app.get(
    "/v1/sessions/{session_id}/elements",
    responses=_KEYWORD_RESPONSES,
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
    responses=_KEYWORD_RESPONSES,
)
async def get_pagesource(session_id: str):
    """
    Capture the page source from the current session.
    Returns the page source result.
    """
    return await run_keyword_endpoint(session_id, "capture_pagesource")

@app.get(
    "/v1/sessions/{session_id}/screen_elements",
    responses=_KEYWORD_RESPONSES,
)
async def screen_elements(session_id: str):
    """
    Capture and get screen elements from the current session.
    Returns the screen elements result.
    """
    return await run_keyword_endpoint(session_id, "get_screen_elements")

@app.get(
    "/v1/sessions/{session_id}/logs",
    responses={
        400: {"description": MSG_INVALID_KEYWORD_REQUEST},
        404: {"description": SESSION_NOT_FOUND},
        500: {"description": MSG_KEYWORD_FAILED},
    },
)
async def get_logs(
    session_id: str,
    level: str = Query("info", description="The lowest level to return: error, warning, info or all"),
    since_last_call: bool = Query(False, description="Only lines that arrived after the last read that set it; lines that read filters out are not returned later"),
    contains: Optional[str] = Query(None, description="Only lines that hold this text, ignoring case"),
    max_lines: int = Query(100, ge=1, description="At most this many lines, the newest"),
):
    """
    Get the app's or browser's log lines from this session, as the Get Logs keyword does:
    logcat or the iOS system and crash logs through Appium, the console and page errors on
    Playwright, and Chrome's browser log on Selenium. Secrets are masked.

    Returns ExecutionResponse with the lines in data.result, oldest first, each as
    {timestamp, level, source, message}.
    """
    params: Dict[str, str | List[str]] = {"level": level, "max_lines": str(max_lines)}
    if since_last_call:
        params["since_last_call"] = "true"
    if contains is not None:
        params["contains"] = contains
    return await run_keyword_endpoint(session_id, "get_logs", params)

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
    session = await _streamed_session(session_id)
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
    session = await _streamed_session(session_id)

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


_WORKSPACE_LOCK_GUARD = threading.Lock()


def _workspace_lock(session: Session) -> threading.Lock:
    with _WORKSPACE_LOCK_GUARD:
        lock = getattr(session, "_workspace_lock", None)
        if lock is None:
            lock = threading.Lock()
            setattr(session, "_workspace_lock", lock)
        return lock


def _read_source_safe(verifier: Verifier) -> str:
    """Capture pagesource, returning a masked string or empty string on failure."""
    try:
        source = verifier.capture_pagesource()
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

        # Serialize per-session screenshot, element, and page-source reads: Playwright's
        # screenshot temporarily injects a stylesheet and PlaywrightPageSource mutates self.tree,
        # so overlapping workspace subscribers would otherwise observe transient DOM diffs.
        def _capture_snapshot() -> Tuple[Any, Any, Optional[str]]:
            with _workspace_lock(session):
                shot = verifier._safe_capture_screenshot_np()
                elems = verifier._collect_interactive_elements(filter_config, shot)
                src = _read_source_safe(verifier) if include_source else None
                return shot, elems, src

        screenshot_np, elements, page_source = await asyncio.to_thread(session.on_device, _capture_snapshot)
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
            workspace_data[KEY_SOURCE] = page_source or ""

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

async def _shared_sample(
    session_id: str, include_source: bool, filter_config: Optional[List[str]]
) -> Optional[Dict[str, Any]]:
    """One workspace sample of a shared session, taken while this server holds it; None while another server runs a step."""
    try:
        session = await session_manager.take(session_id)
    except OpticsError as e:
        if e.code is Code.E0110:
            return None
        raise
    if session is None:
        return None
    try:
        return await _gather_workspace_data(session, include_source, filter_config)
    finally:
        await session_manager.give_back(session_id)


async def _workspace_sample(session: Session, include_source: bool, filter_config: Optional[List[str]]) -> Optional[dict]:
    """The workspace now; with a store, None while another server holds the session."""
    if session_manager.shared is None:
        return await _gather_workspace_data(session, include_source, filter_config)
    return await _shared_sample(session.session_id, include_source, filter_config)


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
            if not await asyncio.to_thread(session_manager.is_open, session.session_id):
                internal_logger.warning(f"Session {session.session_id} no longer exists, ending workspace stream")
                break

            workspace_data = await _workspace_sample(session, include_source, filter_config)
            # No sample while another server holds the session; the heartbeat still goes out on time.
            current_hash = last_hash if workspace_data is None else _compute_workspace_hash(workspace_data)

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

async def event_generator(session: Session):
    """
    Generator for streaming execution events and heartbeats for a session.
    Yields events as SSE data.
    """
    HEARTBEAT_INTERVAL = 15  # seconds
    while True:
        try:
            try:
                event = await asyncio.wait_for(session.event_queue.get(), timeout=HEARTBEAT_INTERVAL)
                internal_logger.debug(f"Streaming event for session {session.session_id}: {event}")
                yield {KEY_DATA: json.dumps(event)}
            except asyncio.TimeoutError:
                # Send heartbeat if no event in interval
                internal_logger.debug(f"Heartbeat for session {session.session_id}")
                yield {KEY_DATA: json.dumps(ExecutionEvent(
                    execution_id=EXECUTION_ID_HEARTBEAT,
                    status=STATUS_HEARTBEAT,
                    message="No new event, sending heartbeat"
                ).model_dump())}
            except Exception as exc:
                internal_logger.error(f"Unexpected error while waiting for event: {exc}")
                yield {KEY_DATA: json.dumps(ExecutionEvent(
                    execution_id=EXECUTION_ID_UNKNOWN,
                    status=STATUS_ERROR,
                    message=f"Unexpected error while waiting for event: {exc}"
                ).model_dump())}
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
    },
)
async def delete_session(session_id: str):
    """
    Cancel any in-flight keyword, then terminate the session and its driver once.
    """
    async with _holding(session_id) as session:
        parts = list(session.devices.values()) or [session]
        for part in [session, *session.devices.values()]:
            cancel = getattr(part, "cancel_event", None)
            if cancel is not None:
                cancel.set()
        acquired_locks: list[asyncio.Lock] = []
        deadline = asyncio.get_running_loop().time() + _STOP_DRAIN_TIMEOUT_S
        try:
            for part in parts:
                await _acquire_locks_for_stop(part, deadline, acquired_locks)
            with _as_http():
                await asyncio.to_thread(session_manager.terminate_session, session_id)
        finally:
            for lock in reversed(acquired_locks):
                lock.release()
    started = session.group.session_id
    if session_manager.get_session(started) is None:
        session_owners.release(started)
    internal_logger.info(f"Terminated session: {session_id}")
    return TerminationResponse()


app.include_router(locator_routes.router(_step_session, _sharing))
