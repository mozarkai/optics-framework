"""Non-UI session controller for ``optics live`` (TUI lives in ``live_tui``)."""

import os
import re
import csv
import sys
import time
import difflib
import shlex
import shutil
import logging
import tempfile
import subprocess  # nosec B404 - used only for local adb/idevice_id device discovery
import inspect
from contextlib import contextmanager
from functools import partial
from dataclasses import dataclass, field
from enum import Enum
from datetime import datetime
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import yaml

from optics_framework.common import fallback, keyword_outcome, test_context, trajectory, utils
from optics_framework.common.config_handler import (
    Config, DependencyConfig, config_from, is_devices_block, load_project_yaml, resolve_config_file,
)
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.agent_core import (
    TYPED_VALUE_PARAMS,
    Field,
    Focus,
    Value,
    bind,
    element_params,
    keyword_line,
    mask_typed_secret,
    runner_params,
    secret_element,
    secret_hint,
    typed_secret,
)
from optics_framework.common.screen_snapshot import (
    REDACTED, RefTable, Row, Snapshot, element_name, read_screen, render_rows,
)
from optics_framework.common.logging_config import (
    SENSITIVE_PREFIX,
    TextLogFormatter,
    internal_logger,
    initialize_handlers,
    is_secret_value,
    use_secrets,
)
from optics_framework.common.http_secrets import LEARNED_SECRET_MIN_LENGTH
from optics_framework.common.models import ElementData, TemplateData
from optics_framework.common.session_manager import SessionManager, Session
from optics_framework.common.runner.data_reader import (
    CSVDataReader,
    YAMLDataReader,
    csv_rows,
    read_api_files,
    test_steps,
)
from optics_framework.common.runner.step_params import split_store_as_params, step_arguments, step_candidates
from optics_framework.common.utils import escape_csv_value, walk_project
from optics_framework.common.nl_agent import (
    NaturalLanguageAgent,
    AgentStep,
    AgentResult,
)
from optics_framework.api import ActionKeyword
from optics_framework.api.flow_control import loop_values
from optics_framework.api.keywords import build_keywords
from optics_framework.helper.execute import (
    discover_templates,
    find_files,
    identify_file_content,
    load_modules,
    merge_project_popup_rules,
)


_INTERNAL_LOGGER_NAME = "optics.internal"
_EXECUTION_LOGGER_NAME = "optics.execution"
_NO_DRIVER_LABEL = "no-driver"
# The capabilities that name what a driver targets, first match wins; tn3270 falls back to its url.
_TARGET_KEYS: Dict[str, tuple[str, ...]] = {
    "appium": ("udid", "deviceName", "deviceUDID"),
    "selenium": ("browserName", "browserURL"),
    "playwright": ("browser",),
    "chrome": ("profile", "browser"),
    "ble": ("serial", "port", "platform"),
    "tn3270": ("lu_name", "host"),
}
_PLATFORM_AUTOMATION = {"android": "UiAutomator2", "ios": "XCUITest"}
# A prompt answer goes into no field on the screen, so it is secret only when marked @: or already a secret.
_ANSWER_PARAMS = {"handle_dialogs": "text"}
_SECRET_PARAMS = {**TYPED_VALUE_PARAMS, **_ANSWER_PARAMS}
Typing = tuple[dict[str, Value], Field | None, Field | None]


class ActionStatus(str, Enum):
    """Status of a single keyword execution (str-valued, so it compares as a string)."""

    PASS = "PASS"  # nosec B105 - enum member name, not a credential
    FAIL = "FAIL"
    INFO = "INFO"
    RUNNING = "RUNNING"
    WARN = "WARN"


class NLRunStatus(str, Enum):
    """Terminal status of a natural-language run."""

    PASS = "PASS"  # nosec B105 - enum member name, not a credential
    UNVERIFIED = "UNVERIFIED"
    FAIL = "FAIL"
    ABORTED = "ABORTED"
    MAX_STEPS = "MAX_STEPS"


class NLStepKind(str, Enum):
    """Kind of streamed event from a natural-language run."""

    THINKING = "thinking"
    KEYWORD = "keyword"
    NOTE = "note"


_NL_STATUS_MAP: Dict[str, NLRunStatus] = {
    "done": NLRunStatus.PASS,
    "done_unverified": NLRunStatus.UNVERIFIED,
    "failed": NLRunStatus.FAIL,
    "aborted": NLRunStatus.ABORTED,
    "exhausted": NLRunStatus.MAX_STEPS,
}
_KEPT_RUNS =frozenset({"done", "done_unverified"})


@dataclass
class ActionResult:
    """Outcome of a single keyword execution, ready to render in the history pane."""

    raw: str
    keyword: str = ""
    params: List[str] = field(default_factory=list)
    status: ActionStatus = ActionStatus.PASS
    elapsed: float = 0.0
    strategy: Optional[str] = None
    message: Optional[str] = None
    error: BaseException | None = None
    value: Any = None
    recorded: bool = False
    # What the store held under each name the step's ``store_as`` kept, before the step (None: nothing).
    stored: Dict[str, Optional[List[str]]] = field(default_factory=dict)
    # Set by the TUI when this entry belongs to a natural-language run, so the
    # history pane can render it as an indented child / muted thinking line.
    nl_child: bool = False
    nl_thinking: bool = False


@dataclass
class NLStep:
    """A single streamed event from a natural-language run, for the history pane."""

    kind: NLStepKind
    text: str
    result: Optional[ActionResult] = None  # set when kind == NLStepKind.KEYWORD


@dataclass
class NLSummary:
    """Terminal summary of a natural-language run."""

    instruction: str
    status: NLRunStatus
    steps: int = 0
    elapsed: float = 0.0
    message: Optional[str] = None


def keyword_to_title(func_name: str) -> str:
    """Convert a snake_case keyword name to CSV Title Case (e.g. ``press_element`` -> ``Press Element``)."""
    return " ".join(word.capitalize() for word in func_name.split("_"))


class SaveConflictError(Exception):
    """Raised by ``LiveController.save`` on existing test case/module names when ``allow_append`` is False."""

    def __init__(self, conflicts: List[Tuple[str, str]]):
        self.conflicts = conflicts
        joined = ", ".join(f"{kind} {name!r}" for kind, name in conflicts)
        super().__init__(f"Already exists: {joined}")


class UnsavedStepsError(Exception):
    """Raised by :meth:`LiveController.select_device` while steps recorded on the selected device are not saved."""

    def __init__(self, device: str, count: int):
        super().__init__(f"{count} recorded step(s) on {device} are unsaved.")


@dataclass
class SaveResult:
    """Outcome of a successful :meth:`LiveController.save`."""

    modules_path: str
    test_cases_path: str
    elements_path: str
    artifacts_path: Optional[str]
    test_case: str
    module_name: str
    step_count: int
    appended_module: bool
    appended_test_case: bool


_CONFIG_KEYS = frozenset({
    "driver_sources", "element_sources", "elements_sources",
    "text_detection", "image_detection", "llm_models", "nl_agent",
    "log_level", "json_log", "file_log",
})


def _config_from_yaml(path: str, folder_path: str) -> Optional[Config]:
    """Parse a config-like YAML into ``Config``, raising ``OpticsError`` on malformed config files and returning None for non-config YAML."""
    is_named_config = os.path.basename(path).lower() in ("config.yaml", "config.yml")
    try:
        data = load_project_yaml(path) or {}
    except OSError as exc:
        internal_logger.debug("Skipping unreadable YAML %s: %s", path, exc)
        return None
    except yaml.YAMLError as exc:
        if is_named_config:
            raise OpticsError(Code.E0501, message=f"Failed to parse {path}: {exc}") from exc
        internal_logger.debug("Skipping malformed YAML %s: %s", path, exc)
        return None
    if not isinstance(data, dict) or not (set(data.keys()) & _CONFIG_KEYS or is_devices_block(data.get("devices"))):
        return None
    data = resolve_config_file(data, folder_path)
    try:
        return config_from(data)
    except OpticsError as exc:
        raise OpticsError(exc.code, message=f"Invalid config in {path}: {exc.message}") from exc


def _load_partial_config(folder_path: str) -> Optional[Config]:
    """Load the first YAML in ``folder_path`` that looks like an Optics config."""
    for root, _dirs, files in walk_project(folder_path):
        for fname in files:
            if not fname.lower().endswith((".yml", ".yaml")):
                continue
            config = _config_from_yaml(os.path.join(root, fname), folder_path)
            if config is not None:
                return config
    return None


def _has_enabled(sources: List[Dict[str, DependencyConfig]]) -> bool:
    return any(details.enabled for item in sources for _name, details in item.items())


def _enabled_drivers(config: Config) -> List[str]:
    """Names of every enabled driver source in ``config``."""
    return [
        name
        for item in config.driver_sources
        for name, details in item.items()
        if details.enabled
    ]


def _check_stack(config: Config, owner: str, *, allow_driverless: bool = False) -> None:
    """Refuse a stack that live cannot drive: one enabled driver with an elements source, or none when allowed."""
    drivers = _enabled_drivers(config)
    if not drivers and not allow_driverless:
        raise OpticsError(
            Code.E0501, message=f"{owner}No enabled driver in config.yaml's driver_sources."
        )
    if len(drivers) > 1:
        raise OpticsError(
            Code.E0501,
            message=(
                f"{owner}optics live supports exactly one enabled driver; found: {', '.join(drivers)}. "
                "Enable just one driver_source."
            ),
        )
    if drivers and not _has_enabled(config.elements_sources) and not _has_enabled(config.audio_sources):
        raise OpticsError(
            Code.E0501, message=f"{owner}No enabled source in config.yaml's elements_sources."
        )


def _compose_config(folder_path: Optional[str]) -> Config:
    """Load and validate ``config.yaml`` for a live session (config-driven, no auto-defaults)."""
    config = _load_partial_config(folder_path) if folder_path else None
    if config is None:
        raise OpticsError(
            Code.E0501,
            message=(
                "optics live needs a config.yaml in the project folder "
                "(with one enabled driver and elements source, or no driver for API/flow-only projects). "
                "See optics_framework/samples/ (android=appium, browser=playwright)."
            ),
        )
    for device in config.devices:
        _check_stack(config.for_device(device), f"Device {device}: ")
    if not config.devices:
        _check_stack(config, "", allow_driverless=True)
    config.popup_rules = merge_project_popup_rules(config.popup_rules, folder_path)
    return config


def _mask_typed(param: str, secret: str) -> str:
    """``param`` with the value typed into a secret field masked, whether given alone or as ``name=value``."""
    if param == secret:
        return trajectory.MASK
    return param[: -len(secret)] + trajectory.MASK if param.endswith("=" + secret) else param


def _marked_value(param: str) -> str:
    """The ``@:`` value ``param`` gives, alone or as ``name=value``, without its prefix; empty when it gives none."""
    name, sep, value = param.partition("=")
    value = value if sep and name.isidentifier() else param
    return value[len(SENSITIVE_PREFIX):] if value.startswith(SENSITIVE_PREFIX) else ""


def _mask_marked(param: str) -> str:
    """``param`` with its whole ``@:`` value masked: the log masking stops at a space and skips a short value."""
    value = _marked_value(param)
    return param[: -len(value)] + trajectory.MASK if value else param


def _undefined_element(name: str) -> OpticsError:
    return OpticsError(Code.E0901, message=f"Named element '{name}' is not defined in this project's elements.")


class LiveController:
    """Long-lived session controller keeping driver(s) open across interactive keyword calls and recordings."""

    device: Optional[str] = None

    def __init__(self, folder_path: Optional[str] = None):
        if folder_path:
            self.folder_path = os.path.abspath(folder_path)
            if not os.path.isdir(self.folder_path):
                raise OpticsError(Code.E0501, message=f"Invalid project folder: {self.folder_path}")
        else:
            self.folder_path = os.getcwd()

        config = _compose_config(self.folder_path)
        config.project_path = self.folder_path
        # One timestamp per session, shared by the log file and the screenshots dir so
        # they correlate (logs/optics_live_<stamp>.log ↔ screenshots/session_<stamp>/).
        self._session_stamp: str = datetime.now().astimezone().strftime("%Y-%m-%dT%H-%M-%S")
        # Route framework-generated artifacts (the auto pre-/post-action screenshots
        # written by @with_self_healing, AOI captures, etc.) to a persistent per-session
        # folder under the project's screenshots/ so they survive /quit — every keyword
        # (typed or NL-driven) leaves a visual record without needing /save.
        self._artifacts_dir: str = os.path.join(
            self.folder_path, "screenshots", f"session_{self._session_stamp}"
        )
        os.makedirs(self._artifacts_dir, exist_ok=True)
        config.execution_output_path = self._artifacts_dir
        self.config: Config = config
        initialize_handlers(self.config)

        self.templates: TemplateData = discover_templates(self.folder_path)
        self.manager = SessionManager()
        # No test cases yet; elements are loaded lazily on first use. Modules are loaded now, so a popup rule can run one.
        devices = list(self.config.devices)
        _, module_files, _, api_files, _, _ = find_files(self.folder_path)
        self.session_id: str = self.manager.create_session(
            self.config,
            None,
            load_modules(module_files),
            ElementData(),
            read_api_files(api_files, self.folder_path),
            self.templates,
            devices=devices,
        )
        session = self.manager.get_session(self.session_id)
        if session is None:  # pragma: no cover - defensive
            raise OpticsError(Code.E0702, message="Failed to create live session")
        self.session: Session = session

        self.keyword_map: Dict[str, Callable[..., Any]] = {}
        self._action_keyword: Optional[ActionKeyword] = None
        try:
            if devices:
                session.connect()
                self.device, self.session = devices[0], session.devices[devices[0]]
            self._build_registry()
        except BaseException:
            self.manager.terminate_session(self.session_id)
            raise

        # Per-session log file. Lives under <project>/logs/ so it survives /quit
        # (unlike the tempdir holding screenshots, which is rebuildable). Attached
        # to both optics loggers so we get internal + execution chronologically
        # interleaved — the most useful view when debugging a session.
        self._live_log_handler: Optional[logging.Handler] = None
        self.live_log_path: Optional[str] = self._setup_live_logging()

        self._elements_loaded = False
        self.recorded: List[Tuple[str, List[str]]] = []
        self.saved = True
        # Every keyword and instruction of the session, passed or failed, for /export; nothing is written until then.
        self.trace = trajectory.Builder()
        self.driver_type: str = self._enabled_driver_name()
        self.active_target_label: Optional[str] = self._get_target_id_from_config()

        self._nl_agent: Optional[NaturalLanguageAgent] = None
        self._nl_available: Optional[bool] = None
        self._agent_elements: set[str] = set()
        self._secret_names: set[str] = set()
        # Values this session typed as written into a secret field or gave as a secret prompt answer: /save moves them in every step.
        self._typed_secrets: set[str] = set()
        # A value that store_as kept is read again in each run, so /save does not write it as an element.
        self._stored_names: set[str] = set()
        # What the store held under a name before the steps not yet saved stored into it (None: nothing), for a discard.
        self._unsaved_stores: dict[str, Optional[List[str]]] = {}
        # The same, for the natural-language run in progress: its steps are kept or dropped as one.
        self._run_stores: dict[str, Optional[List[str]]] = {}
        self._focus = Focus()

    def _setup_live_logging(self) -> Optional[str]:
        """Attach a per-session ``FileHandler`` to both optics loggers under ``<project>/logs/`` (survives console silencing)."""
        log_dir = os.path.join(self.folder_path, "logs")
        try:
            os.makedirs(log_dir, exist_ok=True)
        except OSError as exc:
            internal_logger.error("Could not create log dir %s: %s", log_dir, exc)
            return None
        log_path = os.path.join(log_dir, f"optics_live_{self._session_stamp}.log")
        handler = logging.FileHandler(log_path, encoding="utf-8")
        handler.setLevel(logging.DEBUG)  # let the loggers' own levels gate volume
        handler.setFormatter(
            TextLogFormatter(
                "%(asctime)s %(levelname)-7s %(name)s | %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        )
        for logger in (
            logging.getLogger(_INTERNAL_LOGGER_NAME),
            logging.getLogger(_EXECUTION_LOGGER_NAME),
        ):
            logger.addHandler(handler)
            # Default level (NOTSET) inherits from root, which is WARNING. We want
            # INFO so the framework's "Locating element", "Trying X strategy",
            # "Pressing at coordinates" lines actually land in the file.
            if logger.level == logging.NOTSET or logger.level > logging.INFO:
                logger.setLevel(logging.INFO)
        self._live_log_handler = handler
        return log_path

    def _teardown_live_logging(self) -> None:
        if self._live_log_handler is None:
            return
        for logger in (
            logging.getLogger(_INTERNAL_LOGGER_NAME),
            logging.getLogger(_EXECUTION_LOGGER_NAME),
        ):
            try:
                logger.removeHandler(self._live_log_handler)
            except ValueError:
                pass
        try:
            self._live_log_handler.close()
        except Exception:  # nosec B110 # pragma: no cover - defensive cleanup
            pass
        self._live_log_handler = None

    def _build_registry(self) -> None:
        """Build the keyword map exactly as the normal runner does (RunnerFactory)."""
        keywords = build_keywords(self.session, device=self.session.driver is not None)
        self.keyword_map = keywords.keyword_map
        self._action_keyword = keywords.action_keyword

    def keyword_names(self) -> List[str]:
        """Sorted list of available keyword names (snake_case), live from the registry."""
        return sorted(self.keyword_map.keys())

    def keyword_signature(self, func_name: str) -> Optional[str]:
        """Return a ghost-text parameter hint like ``press_element <element> [repeat]``."""
        method = self.keyword_map.get(func_name)
        if method is None:
            return None
        try:
            sig = inspect.signature(method)
        except (TypeError, ValueError):
            return None
        parts: List[str] = [func_name]
        for name, param in sig.parameters.items():
            if name == "self":
                continue
            # Keywords take plain positional/keyword params; skip variadic kinds
            # that can't render as a discrete ghost-text token.
            if param.kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.VAR_KEYWORD):
                continue
            if param.kind == inspect.Parameter.VAR_POSITIONAL:
                parts.append(f"[{name}...]")
            elif param.default is inspect.Parameter.empty:
                parts.append(f"<{name}>")
            else:
                parts.append(f"[{name}]")
        return " ".join(parts)

    def _iter_element_files(self) -> Iterator[Tuple[str, str]]:
        """Yield ``(path, lowercased_name)`` for every CSV/YAML under the project."""
        for root, _dirs, files in walk_project(self.folder_path):
            for fname in files:
                lname = fname.lower()
                if lname.endswith((".csv", ".yml", ".yaml")):
                    yield os.path.join(root, fname), lname

    @staticmethod
    def _merge_elements(read: Dict[str, List[str]], elements: ElementData) -> None:
        """Merge the elements one file holds into ``elements`` (dedup per name)."""
        for name, values in read.items():
            for value in values:
                existing = elements.get_element(name) or []
                if value not in existing:
                    elements.add_element(name, value)

    def ensure_elements_loaded(self) -> None:
        """Load named elements from the project on first use (not eagerly at startup).

        An elements file the reader refuses raises its ``OpticsError`` before any file is merged, and the
        next call reads the project again, so the step shows the refusal and a fixed file loads.
        """
        if self._elements_loaded:
            return
        csv_reader = CSVDataReader()
        yaml_reader = YAMLDataReader()
        reads: List[Dict[str, List[str]]] = []
        for path, lname in self._iter_element_files():
            try:
                if "elements" not in identify_file_content(path):
                    continue
                reader = csv_reader if lname.endswith(".csv") else yaml_reader
                reads.append(reader.read_elements(path))
            except OpticsError:
                raise
            except Exception as exc:  # pragma: no cover - defensive
                internal_logger.debug("Failed to load elements from %s: %s", path, exc)
        # Every device reads the store of the session that holds them, so that is where a project's elements go.
        group = self.session.group
        elements = group.elements if self.session.elements is not None else ElementData()
        for read in reads:
            self._merge_elements(read, elements)
        group.elements = elements
        self._elements_loaded = True

    def element_names(self) -> List[str]:
        """Names of loaded elements (loads them on first call)."""
        self.ensure_elements_loaded()
        if self.session.elements is None:
            return []
        return sorted(self.session.elements.elements.keys())

    def element_first_locator(self, name: str) -> Optional[str]:
        """First (highest-priority) locator for an element, for inline autocomplete display."""
        if self.session.elements is None:
            return None
        if name in self._secret_names:
            return REDACTED
        return self.session.elements.get_first(name)

    def run_keyword(self, raw: str) -> ActionResult:
        """Execute and record one keyword call with runner-style ``${element}``, ``key=value``, and ``store_as`` handling (blocking)."""
        raw = raw.strip()
        start = time.time()
        try:
            tokens = shlex.split(raw, posix=True)
        except ValueError:
            tokens = raw.split()
        if not tokens:
            return ActionResult(raw=raw, status=ActionStatus.FAIL, message="Empty input")

        func_name, params = self._match_keyword(tokens)
        if func_name is None:
            device_kw = self._match_device_keyword(tokens) if self._action_keyword is None else None
            if device_kw is not None:
                return ActionResult(
                    raw=raw,
                    keyword=device_kw,
                    status=ActionStatus.FAIL,
                    message=f"Keyword '{device_kw}' needs an enabled driver in config.yaml's driver_sources.",
                )
            guessed = " ".join(tokens[:2])
            return ActionResult(
                raw=raw,
                keyword=guessed,
                status=ActionStatus.FAIL,
                message=self._unknown_keyword_message(guessed),
            )

        method = self.keyword_map[func_name]
        self._use_session_secrets()

        try:
            call_params, store_as = split_store_as_params(params)
            param_candidates = step_candidates(method, call_params, self._session_elements(), _undefined_element)
        except OpticsError as exc:
            try:
                secret = self._typing_and_secret(method, func_name, params)[1]
            except OpticsError:
                return self._never_ran(raw, func_name, params, exc, start, hidden=self._typed_value(method, func_name, params))
            return self._never_ran(raw, func_name, params, exc, start, secret=secret)

        if self._action_keyword is not None:
            self._action_keyword._start_popup_run()
        try:
            typing, secret = self._typing_and_secret(method, func_name, call_params)
        except OpticsError as unread:
            return self._never_ran(raw, func_name, params, unread, start, hidden=self._typed_value(method, func_name, call_params))
        with trajectory.collecting_heals() as heals:
            result = self._attempt_combos(method, param_candidates, raw, func_name, params, start, store_as=store_as)
        self._trace_typed(raw, func_name, params, result, heals, start, secret=secret)
        if result.status is ActionStatus.PASS:
            self._focus.moved(func_name, typing[1])
            self._keep_stores(result.stored)
            self.recorded.append((func_name, self._typed_params(method, func_name, params, typing, secret, store_as)))
            self.saved = False
            result.recorded = True
        return result

    def _keep_stores(self, stored: dict[str, Optional[List[str]]], written: set[str] | None = None) -> None:
        """Note what the store held under each name before the recorded steps, and the names that they write: ``written``, else each one."""
        for name, held in stored.items():
            self._unsaved_stores.setdefault(name, held)
            # Only omit from elements.csv names that did not already hold an element before the step stored into them.
            if held is None and (written is None or name in written):
                self._stored_names.add(name)

    def _put_back(self, stored: dict[str, Optional[List[str]]]) -> None:
        """Give the store what it held under each name before the steps that are now dropped."""
        if not stored:
            return
        held = self.session.group.elements.elements
        for name, before in stored.items():
            if before is None:
                del held[name]
            else:
                held[name] = before

    def _match_keyword(self, tokens: List[str]) -> Tuple[Optional[str], List[str]]:
        """Match leading tokens (longest first) against ``keyword_map``, accepting Title Case and snake_case."""
        for count in range(len(tokens), 0, -1):
            candidate = "_".join(tokens[:count]).lower()
            if candidate in self.keyword_map:
                return candidate, tokens[count:]
        return None, []

    def _match_device_keyword(self, tokens: List[str]) -> Optional[str]:
        """Resolve leading tokens against device-requiring keywords when no driver is enabled."""
        from optics_framework.api.keywords import device_keyword_names

        device_keywords = device_keyword_names()
        for count in range(len(tokens), 0, -1):
            candidate = "_".join(tokens[:count]).lower()
            if candidate in device_keywords:
                return candidate
        return None

    def _unknown_keyword_message(self, guessed: str) -> str:
        """Build an unknown-keyword error with the closest ``keyword_map`` suggestion."""
        normalized = "_".join(guessed.split()).lower()
        matches = difflib.get_close_matches(normalized, self.keyword_map.keys(), n=1, cutoff=0.6)
        suggestion = f" Did you mean '{matches[0]}'?" if matches else ""
        return (
            f"Unknown keyword: '{guessed}'. Keywords use snake_case — "
            f"run `optics list` (e.g. launch_app, validate_element).{suggestion}"
        )

    def _signature_hint_message(self, func_name: str) -> str:
        """Format a usage hint from ``keyword_signature`` when call arguments fail to bind."""
        signature = self.keyword_signature(func_name)
        expected = signature.split(" ", 1)[1] if signature else None
        expected_part = f"expected {expected} — " if expected else ""
        return (
            f"Couldn't run '{func_name}': {expected_part}"
            "check `optics list` or Tab-complete for the signature."
        )

    def _run_single_combo(self, method: Callable[..., Any], combo: Tuple[str, ...], store_as: str | None = None) -> tuple[Any, str | None]:
        """Run one combination; returns its value and strategy, raising E0401 for an error logged without a raise."""
        with keyword_outcome.capture() as outcome:
            positional, keywords = step_arguments(method, combo, self._session_elements(), _undefined_element)
            value, _ = self.session.on_device(
                utils.call_and_store, self.session.elements, method, positional, keywords, store_as
            )
        if outcome.silent is not None:
            raise OpticsError(Code.E0401, message=outcome.silent)
        return value, outcome.strategy

    def _attempt_combos(
        self, method: Callable[..., Any], param_candidates: List[List[str]],
        raw: str, func_name: str, params: List[str], start: float, *, store_as: str | None = None,
    ) -> ActionResult:
        """Try the fallback combinations in order; return the first success, with what its ``store_as`` replaced."""
        self.ensure_elements_loaded()
        held = dict(self.session.group.elements.elements)
        kept: set[str] = set()
        keeping = test_context.step_stores.set(kept)
        try:
            value, strategy = fallback.run(
                param_candidates, partial(self._run_single_combo, method, store_as=store_as), f"'{func_name}'"
            )
        # Surfaced to the user, never crashes the controller.
        except Exception as exc:  # noqa: BLE001
            # A keyword can store its value and then fail the step through an error it only logged.
            self._put_back({name: held.get(name) for name in kept})
            return ActionResult(
                raw=raw,
                keyword=func_name,
                params=params,
                status=ActionStatus.FAIL,
                elapsed=time.time() - start,
                message=self._failure_message(func_name, exc),
                error=exc,
            )
        finally:
            test_context.step_stores.reset(keeping)
        return ActionResult(
            raw=raw,
            keyword=func_name,
            params=params,
            status=ActionStatus.PASS,
            elapsed=time.time() - start,
            strategy=strategy,
            message=self._start_notes(func_name),
            value=value,
            stored={name: held.get(name) for name in kept},
        )

    def _start_notes(self, func_name: str) -> str | None:
        """What the drivers learned when ``launch_app`` started the session, such as an app that stays behind other windows."""
        if func_name != "launch_app":
            return None
        drivers = self.session.optics.get_driver().instances
        return " ".join(note for driver in drivers for note in driver.session_notes()) or None

    def _failure_message(self, func_name: str, exc: Exception) -> str:
        if isinstance(exc, (TypeError, ValueError)):
            internal_logger.debug("'%s' failed with %s: %s", func_name, type(exc).__name__, exc)
            return self._signature_hint_message(func_name)
        return self._format_error(exc)

    def _agent_call(self, keyword: str, params: dict[str, Value]) -> tuple[Any, str | None]:
        """Run one agent call as ``name=value`` params, each list a fallback; returns its value and strategy."""
        method = self.keyword_map[keyword]
        call_params, store_as = split_store_as_params(params)
        values = [v for v in call_params.values() if not isinstance(v, list)]
        expanded = iter(step_candidates(method, values, self._session_elements(), _undefined_element))
        candidates = [
            [f"{name}={v}" for v in (value if isinstance(value, list) else next(expanded))]
            for name, value in call_params.items()
        ]
        result = self._attempt_combos(method, candidates, keyword, keyword, [], time.time(), store_as=store_as)
        if result.error is not None:
            raise result.error
        for name, before in result.stored.items():
            self._run_stores.setdefault(name, before)
        return result.value, result.strategy

    def _typing_and_secret(self, method: Callable[..., Any], func_name: str, params: list[str]) -> tuple[Typing, str]:
        """The step's typing, and the raw value it types into a secret field or gives as a secret prompt answer.

        That value, and each value held by a ``${name}`` it fills into a secret field, is masked in every later log
        line and everywhere in the trajectory; the step itself keeps the reference. A value typed as written is noted, so
        /save moves it in every step (``_saved_as_secret``); one a ``${name}`` filled is not.
        """
        typing = self._typing(method, func_name, params)
        secret = self._typed_secret(func_name, typing)
        referenced = self._referenced_secrets(func_name, typing)
        if secret:
            self._typed_secrets.add(utils.strip_sensitive_prefix(secret))
        for value in filter(None, (utils.strip_sensitive_prefix(secret), *referenced)):
            mask_typed_secret(value)
            self.trace.typed_secrets.add(value)
        return typing, secret

    def _never_ran(
        self, raw: str, func_name: str, params: list[str], exc: OpticsError, start: float, *, secret: str = "", hidden: str = "",
    ) -> ActionResult:
        """A keyword that failed before it ran: its error as the result, traced with no tool call."""
        failed = ActionResult(
            raw=raw, keyword=func_name, params=params, status=ActionStatus.FAIL,
            message=self._format_error(exc), error=exc, elapsed=time.time() - start,
        )
        self._trace_typed(raw, func_name, params, failed, [], start, secret=secret, hidden=hidden, ran=False)
        return failed

    @staticmethod
    def _typed_value(method: Callable[..., Any], func_name: str, params: list[str]) -> str:
        """The literal value a step would type, read without the screen; a ``${name}`` is a reference, not a value."""
        value_param = TYPED_VALUE_PARAMS.get(func_name, "")
        try:
            bound = bind(method, params, hidden=True) if value_param in inspect.signature(method).parameters else {}
        except ValueError:
            return ""
        value = str(bound.get(value_param) or "")
        return "" if utils.whole_var_name(value) else value

    def _typing(self, method: Callable[..., Any], func_name: str, params: list[str]) -> Typing:
        """``params`` bound, the field they name and the field their typed value goes into, read before the step."""
        value_param = _SECRET_PARAMS.get(func_name, "")
        bound = self._bound(method, params)
        element = str(bound.get("element", ""))
        var = utils.whole_var_name(element) or ""
        locators = (self.session.elements.get_element(var) if var and self.session.elements else None) or [element]
        named = (None, None, (var, *locators)) if element else None
        if func_name in _ANSWER_PARAMS or not bound.get(value_param):
            return bound, named, None
        row, snap, raws = self._focus.into(named, self._screen)
        return bound, named, (row, snap or self._screen(), raws)

    def _typed_secret(self, func_name: str, typing: Typing) -> str:
        """The raw value the step types into a secret field, or its secret prompt answer, else empty."""
        bound, _, into = typing
        value = str(bound.get(_SECRET_PARAMS.get(func_name, ""), ""))
        if func_name in _ANSWER_PARAMS:
            return value if is_secret_value(value) else ""
        return value if into is not None and typed_secret(into, value, self._session_elements().elements) else ""

    def _referenced_secrets(self, func_name: str, typing: Typing) -> list[str]:
        """The values of the ``${name}`` the step fills into a secret field, else none."""
        bound, _, into = typing
        name = utils.whole_var_name(str(bound.get(TYPED_VALUE_PARAMS.get(func_name, ""), "")))
        if into is None or not name:
            return []
        values = (utils.strip_sensitive_prefix(value) for value in self._session_elements().elements.get(name, ()))
        return [value for value in values if typed_secret(into, value)]

    @staticmethod
    def _bound(method: Callable[..., Any], params: list[str]) -> dict[str, Value]:
        """``params`` bound to ``method`` as the runner binds them, hidden params included; empty when they bind to no
        name: a call with no params, or a *args keyword (Run Loop, Condition), whose extra values bind refuses."""
        try:
            return bind(method, params, hidden=True)
        except ValueError:
            return {}

    def _typed_params(
        self, method: Callable[..., Any], func_name: str, params: list[str], typing: Typing, secret: str,
        store_as: str | None,
    ) -> list[str]:
        """``params`` with a raw value typed into a secret field moved to a secret element. Only the screen at the step
        shows the field, so this rule runs as the step is recorded; every other secret is moved at /save."""
        bound, _, into = typing
        if not secret or into is None:
            return params
        typed = {TYPED_VALUE_PARAMS[func_name]: self._secret_reference(secret, secret_hint(into))}
        stored = [f"{utils.STORE_AS}={store_as}"] if store_as else []
        return [*runner_params(method, {**bound, **typed}), *stored]

    def _secret_params(self, func_name: str, params: list[str]) -> list[str]:
        """``params`` as /save writes them, with each param that is a secret (``_saved_as_secret``) moved to a secret
        element, except a locator. A whole ``${name}`` stays a reference, so a replay reads the value then.

        Invoke API also learns ordinary cookie values, and a locator that is one finds its element: moved, it would
        replay as ``<redacted>``."""
        method = self.keyword_map[func_name]
        call_params, store_as = split_store_as_params(params)
        bound = self._bound(method, call_params)
        if not bound:
            return self._recorded_tokens(func_name, params)
        moved = {
            name: self._secret_reference(str(value), "") for name, value in bound.items()
            if name not in element_params(func_name) and self._saved_as_secret(str(value))
        }
        if not moved:
            return params
        stored = [f"{utils.STORE_AS}={store_as}"] if store_as else []
        return [*runner_params(method, {**bound, **moved}), *stored]

    def _recorded_tokens(self, func_name: str, params: list[str]) -> list[str]:
        """``params`` with each token that is a secret moved to a secret element; Run Loop's iterables follow its
        target, one after each variable, wherever store_as stands among them, and are read as the loop reads them."""
        loop = func_name == "run_loop"
        recorded: list[str] = []
        position = 0
        for token in params:
            if not utils.STORE_AS_PATTERN.match(token):
                if self._secret_token(token, loop and position >= 2 and position % 2 == 0):
                    token = self._secret_reference(token, "")
                position += 1
            recorded.append(token)
        return recorded

    def _secret_token(self, token: str, loop_value: bool) -> bool:
        """Whether /save moves ``token`` (``_saved_as_secret``), or, as a Run Loop iterable, one of the values the loop
        reads from it."""
        values = (token, *(loop_values(token) if loop_value else ()))
        return any(self._saved_as_secret(str(value)) for value in values)

    def _saved_as_secret(self, text: str) -> bool:
        """Whether /save moves ``text``: it is marked ``@:``, or it is or holds a secret of this session (a token its
        API calls learned, a value of a secret element, or one it typed as written into a secret field), a longer one
        anywhere inside it, as in ``Bearer <token>``.

        Only this session's own secrets count. The process masks more in its logs, such as a value a ``${name}`` filled
        into a secret field, which is the app's or the project's text that a step written elsewhere, such as an
        assertion of what the app shows, must replay as written. A whole ``${name}`` is never one."""
        if utils.whole_var_name(text):
            return False
        if text.startswith(SENSITIVE_PREFIX):
            return True
        secrets = self._typed_secrets | self._secret_values()
        return text in secrets or any(len(secret) >= LEARNED_SECRET_MIN_LENGTH and secret in text for secret in secrets)

    def _secret_reference(self, value: str, hint: str) -> str:
        """``${name}`` of the secret element that holds ``value``, written ``<redacted>`` by /save."""
        name = secret_element(self._session_elements().elements, self._secret_names, hint, value, self._taken_names())
        self._agent_elements.add(name)
        return "${" + name + "}"

    def _screen(self) -> Snapshot:
        return RefTable().snapshot(self.session.on_device(read_screen, self._action_keyword) or [])

    def _use_session_secrets(self) -> None:
        """Mask the session's secrets on this thread, as the SDK does per call: a command can run on another thread than
        the one that learned them. Elements not loaded yet hold none, and loading them here would fail the command
        before its own step reports a refused elements file."""
        if self.session.elements is not None:
            use_secrets(self.session.elements.secrets)

    def _session_elements(self) -> ElementData:
        self.ensure_elements_loaded()
        if self.session.elements is None:
            self.session.elements = ElementData()
        return self.session.elements

    @staticmethod
    def _format_error(exc: Optional[BaseException]) -> str:
        if exc is None:
            return "Keyword failed"
        if isinstance(exc, OpticsError):
            msg = f"[{exc.code.value}] {exc.message}"
            if exc.code == Code.E0101:
                msg += "  — run `launch_app` first to open the session."
            return msg
        return f"{type(exc).__name__}: {exc}"

    def save(
        self,
        test_case: str,
        module_name: str,
        *,
        allow_append: bool = False,
    ) -> SaveResult:
        """Append recorded actions to ``modules.csv``, ``test_cases.csv``, and the project's elements CSV, then clear the buffer.

        Raises :class:`SaveConflictError` if names already exist and ``allow_append`` is False.
        """
        if not self.recorded:
            raise OpticsError(Code.E0501, message="Nothing recorded to save")
        tc = self._checked_name(test_case, "test case")
        mod = self._checked_name(module_name, "module")

        modules_dir = os.path.join(self.folder_path, "modules")
        test_cases_dir = os.path.join(self.folder_path, "test_cases")
        for directory in (modules_dir, test_cases_dir):
            os.makedirs(directory, exist_ok=True)
        modules_path = os.path.join(modules_dir, "modules.csv")
        test_cases_path = os.path.join(test_cases_dir, "test_cases.csv")

        module_exists = mod in self._existing_names(modules_path, "module_name")
        test_case_exists = tc in self._existing_names(test_cases_path, "test_case")
        if not allow_append:
            conflicts: List[Tuple[str, str]] = []
            if module_exists:
                conflicts.append(("module", mod))
            if test_case_exists:
                conflicts.append(("test case", tc))
            if conflicts:
                raise SaveConflictError(conflicts)

        self._redact_learned_secrets()
        step_count = len(self.recorded)
        self._append_module_csv(modules_path, mod)
        self._append_test_case_csv(test_cases_path, tc, mod)
        elements_path = self._write_elements()

        artifacts_path: Optional[str] = None
        if os.path.isdir(self._artifacts_dir) and os.listdir(self._artifacts_dir):
            destination = os.path.join(self.folder_path, "execution_output", mod)
            if os.path.isdir(destination):
                shutil.rmtree(destination)
            shutil.copytree(self._artifacts_dir, destination)
            artifacts_path = destination

        self.recorded = []
        self._unsaved_stores = {}
        self.saved = True
        return SaveResult(
            modules_path=modules_path,
            test_cases_path=test_cases_path,
            elements_path=elements_path,
            artifacts_path=artifacts_path,
            test_case=tc,
            module_name=mod,
            step_count=step_count,
            appended_module=module_exists,
            appended_test_case=test_case_exists,
        )

    def _redact_learned_secrets(self) -> None:
        """Move each secret in the recorded steps' params to a secret element. Run at /save rather than per step, so a
        value written before the API call that taught the session it is a secret is moved too; it reads no screen."""
        self._use_session_secrets()
        self.recorded = [(func_name, self._secret_params(func_name, params)) for func_name, params in self.recorded]

    @staticmethod
    def _checked_name(name: str, kind: str) -> str:
        """``name`` without surrounding whitespace; E0501 unless only letters, digits, spaces, ``_`` and ``-`` remain."""
        stripped = name.strip()
        if not re.fullmatch(r"[A-Za-z0-9_ -]+", stripped):
            raise OpticsError(
                Code.E0501, message=f"Invalid {kind} name {name!r}: use only letters, digits, spaces, '_' and '-'"
            )
        return stripped

    @staticmethod
    def _read_rows(path: str) -> List[Dict[str, str]]:
        """Existing CSV rows as the runner reads them (empty list when the file does not exist)."""
        if not os.path.isfile(path):
            return []
        with open(path, "r", encoding="utf-8-sig", newline="") as fh:
            return csv_rows(fh)

    def _existing_names(self, path: str, column: str) -> set[str]:
        """Distinct stripped values of ``column`` already present in a CSV."""
        return {
            (row.get(column) or "").strip()
            for row in self._read_rows(path)
            if (row.get(column) or "").strip()
        }

    @staticmethod
    def _write_rows(path: str, header: List[str], rows: List[Dict[str, str]]) -> None:
        """Rewrite ``path`` with ``header`` and ``rows``, coercing missing cells to ``""``."""
        with open(path, "w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=header, extrasaction="ignore")
            writer.writeheader()
            for row in rows:
                writer.writerow({key: (row.get(key) or "") for key in header})

    def _append_module_csv(self, path: str, module_name: str) -> None:
        """Append the recorded keywords as rows for ``module_name``, keeping the file's columns in their order."""
        rows = self._read_rows(path)
        for func_name, params in self.recorded:
            row: Dict[str, str] = {
                "module_name": module_name,
                "module_step": keyword_to_title(func_name),
            }
            for index, value in enumerate(params, start=1):
                row[f"param_{index}"] = escape_csv_value(value)
            rows.append(row)
        header = dict.fromkeys(["module_name", "module_step"])
        for row in rows:
            header.update(dict.fromkeys(key for key in row if key))
        self._write_rows(path, list(header), rows)

    def _append_test_case_csv(self, path: str, test_case: str, module_name: str) -> None:
        """Append the step, for the selected device of a devices block, keeping the file's columns; an exact duplicate is skipped."""
        rows = [{**row, "test_step": step} for row in self._read_rows(path) for step in test_steps(row)]
        step = {"test_case": test_case, "test_step": module_name, **({"device": self.device} if self.device else {})}
        if not any(all((row.get(column) or "").strip() == cell for column, cell in step.items()) for row in rows):
            rows.append(step)
        header = dict.fromkeys(["test_case", "test_step"])
        for row in rows:
            header.update(dict.fromkeys(key for key in row if key and not key.startswith("test_step#")))
        self._write_rows(path, list(header), rows)

    @staticmethod
    def _ensure_elements_stub(path: str) -> None:
        """Create a header-only ``elements.csv`` if one does not already exist."""
        if os.path.isfile(path):
            return
        with open(path, "w", encoding="utf-8", newline="") as fh:
            csv.writer(fh).writerow(["Element_Name", "Element_ID"])

    def _write_elements(self) -> str:
        """Append new session elements to the project's elements CSV, else write the agent's to a new one."""
        self.ensure_elements_loaded()
        existing = self._find_elements_csv()
        if existing is not None:
            self._append_new_elements(existing)
            return existing
        elements_path = os.path.join(self.folder_path, "elements", "elements.csv")
        os.makedirs(os.path.dirname(elements_path), exist_ok=True)
        self._ensure_elements_stub(elements_path)
        self._append_new_elements(elements_path, only=self._agent_elements)
        return elements_path

    def _find_elements_csv(self) -> Optional[str]:
        """Return an existing elements CSV by content header, preferring ``test_data/elements.csv`` then lexicographically first."""
        matches: List[str] = []
        for root, _dirs, files in walk_project(self.folder_path):
            for fname in files:
                if not fname.lower().endswith(".csv"):
                    continue
                path = os.path.join(root, fname)
                if "elements" in identify_file_content(path):
                    matches.append(path)
        if not matches:
            return None
        preferred = os.path.join(self.folder_path, "test_data", "elements.csv")
        if preferred in matches:
            return preferred
        return min(matches)

    def _existing_element_names(self, path: str) -> set[str]:
        """Return lowercased element names already present in ``path`` (case-insensitive header match)."""
        names: set[str] = set()
        for row in self._read_rows(path):
            for key, value in row.items():
                if key is not None and key.strip().lower() == "element_name":
                    name = (value or "").strip()
                    if name:
                        names.add(name.lower())
        return names

    def _append_new_elements(self, path: str, only: Optional[set[str]] = None) -> None:
        """Append missing session elements verbatim to ``path`` (case-insensitive dedupe, repairing a missing trailing newline)."""
        present = self._existing_element_names(path)
        rows = [(escape_csv_value(name), escape_csv_value(value)) for name, value in self._elements_to_save(present, only)]
        if not rows:
            return
        with open(path, "r", encoding="utf-8", newline="") as fh:
            raw = fh.read()
        terminator = "\r\n" if raw.endswith("\r\n") else "\n"
        with open(path, "a", encoding="utf-8", newline="") as fh:
            if raw and not raw.endswith(("\r", "\n")):
                fh.write(terminator)
            csv.writer(fh, lineterminator=terminator).writerows(rows)

    def _stack(self) -> Config:
        """The config that names the driver in use: the selected device's, or the project's without a devices block."""
        return self.session.config if self.device else self.config

    def select_device(self, identifier: str, *, discard: bool = False) -> None:
        """Switch active keywords to ``identifier`` from the devices block; raises ``UnsavedStepsError`` unless ``discard=True``."""
        devices = self.session.group.devices
        if identifier not in devices:
            raise OpticsError(Code.E0501, message=(
                f"config.yaml has devices {', '.join(devices)}, and no device {identifier}." if devices
                else f"config.yaml has no devices block, so it has no device {identifier}."))
        if identifier == self.device:
            return
        if self.recorded and not discard:
            raise UnsavedStepsError(str(self.device), len(self.recorded))
        previous = (self.device, self.session)
        self.device, self.session = identifier, devices[identifier]
        try:
            self._build_registry()
        except Exception:
            self.device, self.session = previous
            raise
        self._discard_recording()
        self.driver_type = self._enabled_driver_name()
        self.active_target_label = self._get_target_id_from_config()
        self._nl_agent = self._nl_available = None
        self._focus = Focus()

    def _discard_recording(self) -> None:
        """Drop the steps not saved, and put back what the store held before they stored into it."""
        self._put_back(self._unsaved_stores)
        self._stored_names -= {name for name, before in self._unsaved_stores.items() if before is None}
        self.recorded, self._unsaved_stores, self.saved = [], {}, True

    def devices(self) -> List[str]:
        """The devices of the config's devices block; none without one."""
        return list(self.session.group.devices)

    def _taken_names(self) -> set[str]:
        """Names a new element cannot have, in lower case: those of the store, and the values of each device."""
        held = (name for entry in self.config.devices.values() for name in entry.values)
        return {name.lower() for name in [*self._session_elements().elements, *held]}

    def _enabled_driver_caps(self) -> Optional[Dict[str, Any]]:
        """Capabilities dict of the (single) enabled driver source, if any."""
        for item in self._stack().driver_sources:
            for _name, details in item.items():
                if details.enabled:
                    return details.capabilities
        return None

    def _enabled_driver_name(self) -> str:
        """Name of the enabled driver source (e.g. ``appium``/``selenium``/``playwright``), or ``""`` when none."""
        drivers = _enabled_drivers(self._stack())
        return drivers[0] if drivers else ""

    def _get_target_id_from_config(self) -> Optional[str]:
        """A driver-appropriate target identifier from the enabled driver's capabilities, or ``None`` when none is set."""
        caps = self._enabled_driver_caps() or {}
        found = next((str(caps[key]) for key in _TARGET_KEYS.get(self.driver_type, ()) if caps.get(key)), None)
        if found or self.driver_type != "tn3270":
            return found
        return next((d.url for item in self.config.driver_sources for d in item.values() if d.enabled and d.url), None)

    @property
    def has_driver(self) -> bool:
        """True when the session has an enabled device driver."""
        return bool(self.driver_type)

    def active_target(self) -> str:
        """Status-bar label for the live target (e.g. ``appium:emulator-5554`` or ``PH1 · appium:emulator-5554``)."""
        label = self.active_target_label
        target = f"{self.driver_type}:{label}" if label else self.driver_type or _NO_DRIVER_LABEL
        return f"{self.device} · {target}" if self.device else target

    def supports_device_switching(self) -> bool:
        """True for single-device Appium sessions, where ``/device`` switches targets by ``udid``."""
        return self.driver_type == "appium" and self.device is None

    def supports_adb_hotplug(self) -> bool:
        """True only for Android Appium sessions, gating the ``adb`` hot-plug monitor."""
        if not self.supports_device_switching():
            return False
        caps = self._enabled_driver_caps() or {}
        return str(caps.get("platformName", "")).lower() == "android"

    @staticmethod
    def list_android_devices() -> List[str]:
        """Connected Android device serials via ``adb devices`` (best effort, never raises)."""
        try:
            output = subprocess.run(  # nosec B603 B607 - fixed argv, no shell, tool from PATH
                ["adb", "devices"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout
        except (FileNotFoundError, subprocess.SubprocessError):
            return []
        devices: List[str] = []
        for line in output.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "device":
                devices.append(parts[0])
        return devices

    @staticmethod
    def list_ios_devices() -> List[str]:
        """Return connected iOS UDIDs via ``idevice_id -l`` (first token per line to ignore ``(USB)``/``(Network)`` suffixes)."""
        try:
            output = subprocess.run(  # nosec B603 B607 - fixed argv, no shell, tool from PATH
                ["idevice_id", "-l"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout
        except (FileNotFoundError, subprocess.SubprocessError):
            return []
        devices: List[str] = []
        for line in output.splitlines():
            tokens = line.split()
            if tokens:
                devices.append(tokens[0])
        return devices

    @staticmethod
    def list_devices() -> List[Tuple[str, str]]:
        """Return connected Android and iOS devices as ``(udid, platform)`` pairs (best effort)."""
        devices: List[Tuple[str, str]] = [
            (serial, "android") for serial in LiveController.list_android_devices()
        ]
        devices.extend((udid, "ios") for udid in LiveController.list_ios_devices())
        return devices

    def _platform_of(self, udid: str) -> Optional[str]:
        """Platform of a connected device, as ``list_devices`` reports it; ``None`` when it is not listed."""
        wanted = udid.strip().lower()
        for serial, platform in self.list_devices():
            if serial.strip().lower() == wanted:
                return platform
        return None

    def _apply_platform_caps(self, caps: Dict[str, Any], platform: str, previous: str, udid: str) -> None:
        """Rewrite the platform capabilities in place for a switch to a device of another platform."""
        from optics_framework.engines.drivers.appium_platforms import get_profile, supported_platforms

        profile = get_profile(platform)
        if profile is None:
            raise OpticsError(
                Code.E0501,
                message=f"Device {udid} is a {platform} device. This session can switch between {supported_platforms()}.",
            )
        caps["platformName"] = profile.label
        caps.pop("appium:platformName", None)
        automation = _PLATFORM_AUTOMATION.get(platform) or profile.default_options.get("automationName")
        if automation:
            caps["automationName"] = automation
        else:
            caps.pop("automationName", None)
        caps.pop("appium:automationName", None)
        prev_profile = get_profile(previous)
        old_caps = prev_profile.app_id_caps if prev_profile is not None else ()
        for old_key, new_key in zip(old_caps, profile.app_id_caps):
            for source, target_key in ((old_key, new_key), (f"appium:{old_key}", f"appium:{new_key}")):
                # An identifier the project already sets for the target platform is the app to keep.
                if source != target_key and source in caps and target_key not in caps:
                    caps[target_key] = caps.pop(source)

    def switch_device(self, udid: str) -> None:
        """Rebuild an Appium session targeting ``udid``."""
        if self.device is not None:
            raise OpticsError(Code.E0501, message="config.yaml names the phone of each device; choose one of its devices with /device <identifier>.")
        if not self.supports_device_switching():
            raise OpticsError(
                Code.E0501,
                message=(
                    f"Device switching is available for Appium sessions only; "
                    f"this session uses {self.driver_type or _NO_DRIVER_LABEL}."
                ),
            )
        caps = self._enabled_driver_caps()
        if caps is not None:
            from optics_framework.engines.drivers.appium_platforms import get_profile, normalize_platform

            # The driver promotes a grouped ``appium:options`` before it reads any capability, so rewrite that shape.
            working = utils.promote_appium_options(dict(caps))
            target = normalize_platform(self._platform_of(udid))
            if not target:
                internal_logger.warning(
                    "Platform of device %s could not be read; keeping configured capabilities.",
                    udid,
                )
            else:
                current = normalize_platform(working.get("platformName") or working.get("appium:platformName"))
                if target != current or get_profile(target) is None:
                    self._apply_platform_caps(working, target, current, udid)
            working["udid"] = udid
            working["deviceName"] = udid
            # Commit only now: a refused switch leaves the session's capabilities as they were.
            caps.clear()
            caps.update(working)
        existing_elements, existing_modules, existing_apis = self.session.elements, self.session.modules, self.session.apis
        self.manager.terminate_session(self.session_id)
        self.session_id = self.manager.create_session(
            self.config,
            None,
            existing_modules,
            existing_elements if existing_elements is not None else ElementData(),
            existing_apis,
            self.templates,
        )
        session = self.manager.get_session(self.session_id)
        if session is None:  # pragma: no cover - defensive
            raise OpticsError(Code.E0702, message="Failed to rebuild session for device switch")
        self.session = session
        self._build_registry()
        self.active_target_label = udid

    def capture_screenshot(self) -> str:
        """Capture the screen to a persistent JPG under ``screenshots/`` (survives ``/quit``) and return its path."""
        if self._action_keyword is None:
            raise OpticsError(
                Code.E0501,
                message="Screenshot capture needs an enabled driver in config.yaml's driver_sources.",
            )
        image = self.session.on_device(self._action_keyword.strategy_manager.capture_screenshot)
        output_dir = os.path.join(self.folder_path, "screenshots")
        os.makedirs(output_dir, exist_ok=True)
        name = "live_capture"
        timestamp = utils.capture_time_stamp()
        utils.save_screenshot(image, name, output_dir=output_dir, time_stamp=timestamp)
        sanitized = re.sub(r"[^a-zA-Z0-9\s_]", "", name)
        return os.path.join(output_dir, f"{timestamp}-{sanitized}.jpg")

    def screenshot_png_bytes(self) -> bytes:
        """Capture the screen as PNG bytes via ``StrategyManager`` without writing a file."""
        if self._action_keyword is None:
            raise OpticsError(
                Code.E0501,
                message="Screenshot capture needs an enabled driver in config.yaml's driver_sources.",
            )
        return self.session.on_device(self._action_keyword.strategy_manager.capture_screenshot_bytes)

    def natural_language_available(self) -> bool:
        """True if a driver and an ``llm_models`` entry are enabled (instantiation errors surface later in ``run_natural_language``)."""
        if self._nl_available is None:
            self._nl_available = (
                self._action_keyword is not None
                and _has_enabled(self.session.config.llm_models)
            )
        return self._nl_available

    def page_source(self) -> Optional[str]:
        """Return stripped page source for the LLM, or None when the active source does not support it."""
        if self._action_keyword is None:  # pragma: no cover - defensive
            return None
        try:
            result = self.session.on_device(self._action_keyword.strategy_manager.capture_pagesource)
        except OpticsError as exc:
            internal_logger.debug("Page source unavailable: %s", exc)
            return None
        if not result:
            return None
        xml_source = result[0]
        return utils.strip_page_source(xml_source) or None

    def screen_elements(self, png: bytes) -> Optional[List[dict]]:
        """Compact interactive elements for the current screen, with bounds scaled against ``png``."""
        return self.session.on_device(read_screen, self._action_keyword, png)

    def _get_nl_agent(self) -> NaturalLanguageAgent:
        """Build (and cache) the NL agent. Raises OpticsError if no LLM is usable."""
        if self._nl_agent is not None:
            return self._nl_agent
        llm = self.session.optics.get_llm()  # may raise E0601 if the engine's extra is missing
        if llm is None or not getattr(llm, "instances", None):
            raise OpticsError(
                Code.E0501,
                message="No LLM engine enabled. Enable a gemini, openai or anthropic entry "
                "under llm_models in config.yaml.",
            )
        settings = self.config.nl_agent
        self._nl_agent = NaturalLanguageAgent(
            llm,
            self.screenshot_png_bytes,
            self.screen_elements,
            self._agent_call,
            self.keyword_map,
            elements=lambda: self._session_elements().elements,
            pagesource_provider=self.page_source,
            max_steps=settings.max_steps,
            curate_on_done=True,
            vision=settings.vision,
            escalation_llm=self._escalation_llm(llm, settings.escalation_model),
            sounds=self.session.audio is not None,
            decider=self.session.optics.get_decider(),
        )
        return self._nl_agent

    def _escalation_llm(self, llm: Any, model: str) -> Any | None:
        """The first enabled engine rebuilt with ``model``; built directly because the factory caches one instance per engine."""
        if not model:
            return None
        entry = next(
            (details for item in self.session.config.llm_models for _name, details in item.items() if details.enabled),
            None,
        )
        if entry is None:
            return None
        config = entry.model_dump()
        config["capabilities"] = {**config.get("capabilities", {}), "model": model}
        return type(llm.instances[0])(config)

    @staticmethod
    def _nl_action_result(step: AgentStep) -> ActionResult:
        """Build the history ``ActionResult`` for an executed-keyword agent step."""
        ex = step.exec_result
        ok = bool(ex and ex.ok)
        if ok:
            message = None
        elif ex:
            message = ex.message
        else:
            message = step.observation
        return ActionResult(
            raw=keyword_line(step.keyword, step.params),
            keyword=step.keyword,
            params=step.params,
            status=ActionStatus.PASS if ok else ActionStatus.FAIL,
            elapsed=ex.elapsed if ex else 0.0,
            strategy=ex.strategy if ex else None,
            message=message,
            value=step.ran.result if step.ran is not None else None,
        )

    def _emit_nl_step(self, step: AgentStep, on_step: Callable[[NLStep], None]) -> None:
        """Translate one agent step into a UI ``NLStep`` via the ``on_step`` callback."""
        if step.observation is None:
            # Decision phase: surface the model's thought before it acts.
            if step.thought:
                on_step(NLStep(kind=NLStepKind.THINKING, text=step.thought))
            return
        if step.action == "keyword" and step.keyword:
            action_result = self._nl_action_result(step)
            on_step(NLStep(kind=NLStepKind.KEYWORD, text=action_result.raw, result=action_result))
        else:
            on_step(NLStep(kind=NLStepKind.NOTE, text=step.observation))

    def run_natural_language(
        self,
        instruction: str,
        on_step: Callable[[NLStep], None],
        should_abort: Optional[Callable[[], bool]] = None,
    ) -> NLSummary:
        """Run a natural-language instruction through the ReAct agent (blocking; AI self-heal disabled during the run).

        Commit-on-done: buffered steps and named elements are kept only when the run finishes done so incomplete runs never pollute ``/save``.
        """
        start = time.time()
        instruction = instruction.strip()
        if not instruction:
            return NLSummary(instruction, NLRunStatus.FAIL, 0, 0.0, "Empty instruction")
        if self._action_keyword is None:
            return NLSummary(
                instruction,
                NLRunStatus.FAIL,
                0,
                0.0,
                "Natural-language mode needs an enabled driver in config.yaml's driver_sources.",
            )

        try:
            agent = self._get_nl_agent()
        except OpticsError as exc:
            self._trace_instruction(instruction, start, [], f"failed: {self._format_error(exc)}")
            return NLSummary(instruction, NLRunStatus.FAIL, 0, time.time() - start, self._format_error(exc))

        heal = self._action_keyword.ai_self_heal_enabled
        self._action_keyword.ai_self_heal_enabled = False
        seen: List[AgentStep] = []

        def emit(step: AgentStep) -> None:
            if all(step is not known for known in seen):
                seen.append(step)
            self._emit_nl_step(step, on_step)

        self._run_stores = {}
        self._use_session_secrets()
        kept = False
        try:
            result: AgentResult = agent.run(instruction, on_step=emit, should_abort=should_abort)
            kept = result.status in _KEPT_RUNS
        except Exception as exc:  # noqa: BLE001 - never crash the controller
            self._trace_instruction(instruction, start, seen, f"failed: {type(exc).__name__}: {exc}")
            return NLSummary(
                instruction, NLRunStatus.FAIL, 0, time.time() - start, f"{type(exc).__name__}: {exc}"
            )
        finally:
            self._action_keyword.ai_self_heal_enabled = heal
            self._focus = Focus()
            if not kept:
                self._put_back(self._run_stores)

        self._trace_instruction(instruction, start, result.steps, f"{result.status}: {result.message or ''}".strip(": "))
        if kept:
            self._commit(result)

        return NLSummary(
            instruction=instruction,
            status=_NL_STATUS_MAP.get(result.status, NLRunStatus.FAIL),
            steps=len(result.successful_steps),
            elapsed=time.time() - start,
            message=result.message,
        )

    def _commit(self, result: AgentResult) -> None:
        """Keep a done run's steps and elements, renaming a new name that matches a session name but for case."""
        steps = result.successful_steps
        session = self._session_elements().elements if result.elements else {}
        for name, values in result.elements.items():
            new = name
            taken = self._taken_names()
            if name.lower() in taken:
                new = element_name(Row("", name, "", ()), taken | {n.lower() for n in result.elements})
                steps = [(keyword, [t.replace(f"${{{name}}}", f"${{{new}}}") for t in tokens]) for keyword, tokens in steps]
            session[new] = values
            self._agent_elements.add(new)
            if name in result.secrets:
                self._secret_names.add(new)
        # Curation can drop the step that stored a value and keep one that reads it: /save then writes that value as an element.
        self._keep_stores(self._run_stores, {
            utils.store_name(token.partition("=")[2]) for _keyword, tokens in steps for token in tokens
            if token.startswith(f"{utils.STORE_AS}=")})
        if steps:
            self.recorded.extend(steps)
            self.saved = False

    # -- Trajectory export --------------------------------------------------------

    def _trace_typed(
        self, raw: str, keyword: str, params: List[str], result: ActionResult, heals: List[dict], start: float,
        *, secret: str = "", hidden: str = "", ran: bool = True,
    ) -> None:
        """A typed keyword as the person's request, then Optics running it: no model chose it.

        A value typed into a secret field is masked everywhere whatever its length, since only longer ones reach the
        log masking, and the screen the keyword left is read once it ran. A value ``hidden`` is masked in this step
        only: the keyword never ran on a screen it could read, so no one can tell whether that value is secret. A
        marked ``@:`` value is masked whole everywhere in the trajectory, as a secret field's value is, since the log
        masking stops at a space and skips a short one. A keyword that never ran has no tool call.
        """
        mask = secret or hidden
        marked = [value for value in map(_marked_value, params) if value]
        self.trace.typed_secrets.update(marked)
        if mask or marked:
            params = [_mask_marked(_mask_typed(param, mask) if mask else param) for param in params]
            raw = " ".join([keyword, *params])
        ok = result.status is ActionStatus.PASS
        lines = ["ok" if ok else "FAIL"]
        if result.strategy:
            lines[0] += f" ({result.strategy})"
        if not ok and result.message:
            lines.append(f"error: {result.message}")
        if ok and result.value is not None:
            lines.append(trajectory.result_line(result.value))
        for value in sorted(filter(None, (mask, *marked)), key=len, reverse=True):
            lines = [line.replace(value, trajectory.MASK) for line in lines]
        if ran:
            lines.append(self._screen_rows())
        self.trace.user(raw, start)
        calls = [(keyword, {"params": params})] if ran else []
        self.trace.agent(raw, calls, "\n".join(lines), time.time(), deterministic=True, heals=heals)

    def _screen_rows(self) -> str:
        """The screen as text rows for the trace; a screen that cannot be read is said so, never a failed keyword."""
        try:
            rows = read_screen(self._action_keyword)
        except OpticsError as exc:
            return f"screen: unreadable ({exc.code})"
        return render_rows(RefTable().snapshot(rows)) if rows is not None else "screen: unreadable"

    def _trace_instruction(self, instruction: str, start: float, steps: List[AgentStep], outcome: str) -> None:
        """An instruction, each step its agent ran with the thought before it, then how the run ended."""
        self.trace.user(instruction, start)
        for step in steps:
            if step.ran is not None:
                trajectory.add_step(self.trace, step.ran, reasoning=step.thought)
        self.trace.agent(outcome or "ended", [], outcome or "ended", time.time())

    def _secret_values(self) -> set[str]:
        """The secret values this session holds: its secret elements' and those marked secret in the project."""
        elements = self._session_elements()
        named = {value for name in self._secret_names for value in elements.elements.get(name, ())}
        return named | set(elements.secrets)

    def export(self, folder: str = "") -> str:
        """Write the session so far as ``trajectory.json`` (ATIF), by default in ``traces/session_<time>/``."""
        if not self.trace.steps:
            raise OpticsError(Code.E0501, message="Nothing to export yet: run a keyword or an instruction first.")
        default = os.path.join(self.folder_path, "traces", f"session_{self._session_stamp}")
        target = os.path.abspath(os.path.join(self.folder_path, folder) if folder else default)
        document = self.trace.document(self.session_id, "live", secrets=self._secret_values())
        return str(trajectory.write(document, target, self.folder_path))

    def _elements_to_save(self, present: set[str], only: set[str] | None = None) -> Iterator[tuple[str, str]]:
        """Session element rows not in ``present`` (and in ``only`` when given), with secrets redacted."""
        elements = self.session.group.elements
        for name, values in (elements.elements if elements is not None else {}).items():
            if name.strip().lower() not in present and name not in self._stored_names and (only is None or name in only):
                # A recorded step that stored over an element read it first: the file keeps what that step read.
                kept = self._unsaved_stores.get(name) or values
                yield from ((name, REDACTED if name in self._secret_names or self._saved_as_secret(value) else value) for value in kept)

    def teardown(self) -> None:
        """Terminate the live session and remove ``_artifacts_dir`` only if empty so captured screenshots survive ``/quit``."""
        try:
            self.manager.terminate_session(self.session_id)
        except Exception as exc:  # pragma: no cover - defensive
            internal_logger.error("Failed to terminate live session: %s", exc)
        try:
            if os.path.isdir(self._artifacts_dir) and not os.listdir(self._artifacts_dir):
                os.rmdir(self._artifacts_dir)
        except OSError:  # pragma: no cover - defensive
            pass
        # Detach the file handler last so any log emitted by terminate_session
        # itself still lands in the session log.
        self._teardown_live_logging()


# Loggers from third-party libraries that talk to the device stack and routinely
# emit WARNINGs we don't want anywhere near the TUI (and which would otherwise
# bubble up to root → lastResort → stderr).
_NOISY_LOGGERS = (
    "selenium",
    "urllib3",
    "appium",
    "asyncio",
    "PIL",
    "easyocr",
    "RapidOCR",
    "websockets",
)


@contextmanager
def _silence_console_logging() -> Iterator[None]:
    """Detach Python console log handlers and mute noisy library loggers (pairs with ``_redirect_stderr_fd`` for C/fd-2 output)."""
    from rich.logging import RichHandler  # local import: keep top-level imports light

    def _is_console_handler(handler: logging.Handler) -> bool:
        if isinstance(handler, RichHandler):
            return True
        # FileHandler / RotatingFileHandler are StreamHandler subclasses — keep them.
        return isinstance(handler, logging.StreamHandler) and not isinstance(handler, logging.FileHandler)

    targets = [
        logging.getLogger(_INTERNAL_LOGGER_NAME),
        logging.getLogger(_EXECUTION_LOGGER_NAME),
        logging.getLogger(),
    ]
    saved: List[Tuple[logging.Logger, logging.Handler]] = []
    saved_propagate: List[Tuple[logging.Logger, bool]] = []
    for logger in targets:
        saved_propagate.append((logger, logger.propagate))
        # Collect first, then detach: removeHandler mutates logger.handlers, so
        # iterating it directly would skip entries.
        console_handlers = [h for h in logger.handlers if _is_console_handler(h)]
        for handler in console_handlers:
            saved.append((logger, handler))
            logger.removeHandler(handler)
    logging.getLogger(_EXECUTION_LOGGER_NAME).propagate = False
    logging.getLogger(_INTERNAL_LOGGER_NAME).propagate = False

    saved_last_resort = logging.lastResort
    logging.lastResort = None

    # Once the console handlers are gone, ``internal_logger`` may have no handlers
    # at all — Python would then emit a one-time "No handlers could be found"
    # warning to stderr. Attach a NullHandler to absorb records silently.
    null_handlers: List[Tuple[logging.Logger, logging.NullHandler]] = []
    for logger in (logging.getLogger(_INTERNAL_LOGGER_NAME), logging.getLogger(_EXECUTION_LOGGER_NAME)):
        nh = logging.NullHandler()
        logger.addHandler(nh)
        null_handlers.append((logger, nh))

    saved_levels: List[Tuple[logging.Logger, int]] = []
    for name in _NOISY_LOGGERS:
        lg = logging.getLogger(name)
        saved_levels.append((lg, lg.level))
        lg.setLevel(logging.CRITICAL)

    try:
        yield
    finally:
        for logger, nh in null_handlers:
            logger.removeHandler(nh)
        for logger, handler in saved:
            logger.addHandler(handler)
        for logger, propagate in saved_propagate:
            logger.propagate = propagate
        logging.lastResort = saved_last_resort
        for lg, lvl in saved_levels:
            lg.setLevel(lvl)


@contextmanager
def _redirect_stderr_fd(target_path: str) -> Iterator[None]:
    """Redirect fd 2 (stderr) via ``os.dup2`` so C extensions and child processes cannot corrupt prompt_toolkit's screen.

    Restored on exit so post-quit output and crash tracebacks reach the real terminal.
    """
    try:
        real_stderr_fd = sys.stderr.fileno()
    except (AttributeError, OSError):
        # sys.stderr is a non-fd stream (e.g. test harness); Python-level swap is sufficient.
        saved_sys_stderr = sys.stderr
        log_file = open(target_path, "w", buffering=1)
        sys.stderr = log_file
        try:
            yield
        finally:
            sys.stderr = saved_sys_stderr
            log_file.close()
        return
    saved_fd = os.dup(real_stderr_fd)
    log_file = open(target_path, "w", buffering=1)  # line-buffered for tail-ability
    saved_sys_stderr = sys.stderr
    try:
        os.dup2(log_file.fileno(), real_stderr_fd)
        sys.stderr = log_file
        yield
    finally:
        try:
            sys.stderr.flush()
        except Exception:  # nosec B110 - best-effort flush during stderr restore
            pass
        os.dup2(saved_fd, real_stderr_fd)
        os.close(saved_fd)
        sys.stderr = saved_sys_stderr
        log_file.close()


def live_main(folder_path: Optional[str] = None) -> None:
    """Entry point for ``optics live``; requires ``config.yaml`` in ``folder_path`` (defaults to cwd)."""
    from optics_framework.helper import updates
    from optics_framework.helper.live_tui import LiveTUI  # local import: heavy UI deps

    try:
        controller = LiveController(folder_path)
    except OpticsError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        sys.exit(1)
    except Exception as exc:  # noqa: BLE001 - surface setup failures cleanly
        print(f"Error: failed to start live session: {exc}", file=sys.stderr)
        sys.exit(1)

    updates.refresh_in_background("live")
    stderr_log_path = os.path.join(tempfile.gettempdir(), "optics_live_stderr.log")
    live_log_path = controller.live_log_path
    try:
        with _silence_console_logging(), _redirect_stderr_fd(stderr_log_path):
            tui = LiveTUI(controller)
            tui.run()
    finally:
        controller.teardown()
    # Post-quit, the user is back on the real terminal. Surface the per-session
    # log path (always written) and the suppressed-stderr log (only if non-empty)
    # so they can tail either when something needs investigating.
    if live_log_path:
        print(f"Session log: {live_log_path}", file=sys.stderr)
    try:
        if os.path.getsize(stderr_log_path) > 0:
            print(f"Suppressed stderr: {stderr_log_path}", file=sys.stderr)
    except OSError:
        pass
    for line in updates.notice_lines():
        print(line, file=sys.stderr)
