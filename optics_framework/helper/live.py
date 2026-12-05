"""Interactive live session controller for the ``optics live`` command.

This module holds the non-UI half of the live experience. It keeps a single
framework :class:`~optics_framework.common.session_manager.Session` alive for
the whole session, resolves and executes individual keywords against it (reusing
the same ``KeywordRegistry`` and ``${element}`` resolution the batch runner uses),
records executed actions, and persists them as framework-compatible CSV modules.

The full-screen terminal UI lives in :mod:`optics_framework.helper.live_tui`.
"""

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

from optics_framework.common import fallback, keyword_outcome, trajectory, utils
from optics_framework.common.config_handler import Config, DependencyConfig, config_from, load_project_yaml, resolve_config_file
from optics_framework.common.error import OpticsError, Code
from optics_framework.common.agent_core import (
    TYPED_VALUE_PARAMS,
    Field,
    Focus,
    Value,
    bind,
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
)
from optics_framework.common.models import ElementData, ApiData, TemplateData
from optics_framework.common.session_manager import SessionManager, Session
from optics_framework.common.runner.data_reader import (
    CSVDataReader,
    YAMLDataReader,
    DataReader,
    csv_rows,
    test_steps,
)
from optics_framework.common.runner.step_params import step_arguments, step_candidates
from optics_framework.common.utils import escape_csv_value
from optics_framework.common.nl_agent import (
    NaturalLanguageAgent,
    AgentStep,
    AgentResult,
)
from optics_framework.api import ActionKeyword
from optics_framework.api.keywords import build_keywords
from optics_framework.helper.execute import (
    discover_templates,
    find_files,
    identify_file_content,
    load_modules,
    merge_project_popup_rules,
)


# Canonical optics logger names, referenced in several handler-management helpers.
_INTERNAL_LOGGER_NAME = "optics.internal"
_EXECUTION_LOGGER_NAME = "optics.execution"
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


# Map NaturalLanguageAgent terminal statuses to the live-session summary status.
_NL_STATUS_MAP: Dict[str, NLRunStatus] = {
    "done": NLRunStatus.PASS,
    "done_unverified": NLRunStatus.UNVERIFIED,
    "failed": NLRunStatus.FAIL,
    "aborted": NLRunStatus.ABORTED,
    "exhausted": NLRunStatus.MAX_STEPS,
}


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
    """Convert a snake_case keyword name to the Title Case form used in CSV modules.

    ``press_element`` -> ``Press Element`` (matches the framework's existing modules).
    """
    return " ".join(word.capitalize() for word in func_name.split("_"))


class SaveConflictError(Exception):
    """Raised by :meth:`LiveController.save` when the requested test case or module
    name already exists in the standard CSVs and the caller has not opted into
    appending.

    ``conflicts`` is a list of ``(kind, name)`` tuples, e.g. ``[("module", "login")]``,
    so the caller can ask the user whether to append or pick a new name.
    """

    def __init__(self, conflicts: List[Tuple[str, str]]):
        self.conflicts = conflicts
        joined = ", ".join(f"{kind} {name!r}" for kind, name in conflicts)
        super().__init__(f"Already exists: {joined}")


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
    """Parse a single YAML file into a ``Config`` if it looks like one, else None.

    Surfaces real errors rather than masking them: a malformed conventional
    ``config.yaml``/``config.yml``, or any config-like file (one carrying a recognised
    top-level key) that fails ``Config`` validation, raises :class:`OpticsError` so the
    user sees the actual cause. Files that aren't config-like (e.g. test-data YAML) are
    skipped silently with ``None``.
    """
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
    if not isinstance(data, dict) or not (set(data.keys()) & _CONFIG_KEYS):
        return None
    data = resolve_config_file(data, folder_path)
    try:
        return config_from(data)
    except OpticsError as exc:
        raise OpticsError(exc.code, message=f"Invalid config in {path}: {exc.message}") from exc


def _load_partial_config(folder_path: str) -> Optional[Config]:
    """Load the first YAML in ``folder_path`` that looks like an Optics config."""
    for root, _dirs, files in os.walk(folder_path):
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


def _compose_config(folder_path: Optional[str]) -> Config:
    """Load and validate the project's ``config.yaml`` for a live session.

    ``optics live`` is driver-agnostic but config-driven: the project must declare
    exactly one enabled driver (appium/selenium/playwright/…) plus at least one enabled
    element source. There are no appium auto-defaults — the driver comes entirely from
    the config, so the same flow works for android/web/iOS/TV.
    """
    config = _load_partial_config(folder_path) if folder_path else None
    if config is None:
        raise OpticsError(
            Code.E0501,
            message=(
                "optics live needs a config.yaml with an enabled driver and elements source "
                "in the project folder. See optics_framework/samples/ "
                "(android=appium, browser=playwright)."
            ),
        )
    drivers = _enabled_drivers(config)
    if not drivers:
        raise OpticsError(
            Code.E0501, message="No enabled driver in config.yaml's driver_sources."
        )
    if len(drivers) > 1:
        raise OpticsError(
            Code.E0501,
            message=(
                f"optics live supports exactly one enabled driver; found: {', '.join(drivers)}. "
                "Enable just one driver_source."
            ),
        )
    if not _has_enabled(config.elements_sources):
        raise OpticsError(
            Code.E0501, message="No enabled source in config.yaml's elements_sources."
        )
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
    """Owns the long-lived session and exposes live keyword/recording operations.

    Unlike the batch runner (which builds a session, runs once, then tears it down),
    this controller keeps the session and its driver open across many keyword calls.
    """

    def __init__(self, folder_path: Optional[str] = None):
        # The folder is optional (defaults to cwd), but a config.yaml IS required:
        # the driver (appium/selenium/playwright/…) comes entirely from the config,
        # which is what makes optics live driver-agnostic.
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
        self.session_id: str = self.manager.create_session(
            self.config,
            None,
            load_modules(find_files(self.folder_path)[1]),
            ElementData(),
            ApiData(),
            self.templates,
        )
        session = self.manager.get_session(self.session_id)
        if session is None:  # pragma: no cover - defensive
            raise OpticsError(Code.E0702, message="Failed to create live session")
        self.session: Session = session

        self.keyword_map: Dict[str, Callable[..., Any]] = {}
        self._action_keyword: Optional[ActionKeyword] = None
        self._build_registry()

        # Per-session log file. Lives under <project>/logs/ so it survives /quit
        # (unlike the tempdir holding screenshots, which is rebuildable). Attached
        # to both optics loggers so we get internal + execution chronologically
        # interleaved — the most useful view when debugging a session.
        self._live_log_handler: Optional[logging.Handler] = None
        self.live_log_path: Optional[str] = self._setup_live_logging()

        self._elements_loaded = False
        self.recorded: List[Tuple[str, List[str]]] = []
        self.saved = True  # nothing recorded yet -> considered "saved"
        # Every keyword and instruction of the session, passed or failed, for /export; nothing is written until then.
        self.trace = trajectory.Builder()
        # The single enabled driver name (e.g. "appium", "selenium", "playwright"),
        # used to drive UI labels and gate device-discovery features.
        self.driver_type: str = self._enabled_driver_name()
        self.active_target_label: Optional[str] = self._get_target_id_from_config()

        # Natural-language mode (lazy): the agent is built on first use and the
        # availability flag is computed from config (an enabled llm_models entry).
        self._nl_agent: Optional[NaturalLanguageAgent] = None
        self._nl_available: Optional[bool] = None
        self._agent_elements: set[str] = set()
        self._secret_names: set[str] = set()
        self._focus = Focus()

    # -- Logging ------------------------------------------------------------------

    def _setup_live_logging(self) -> Optional[str]:
        """Create and attach a per-session log file. Returns the file path or None.

        Routes both ``optics.internal`` and ``optics.execution`` records into one
        chronological file under ``<project>/logs/``. The handler is a plain
        :class:`FileHandler` (not a RotatingFileHandler) — one file per session,
        easy to find, no rotation surprises during a short interactive run.

        The console-suppression context manager (:func:`_silence_console_logging`)
        explicitly excludes :class:`FileHandler` instances, so this handler keeps
        receiving records throughout the TUI's lifetime.
        """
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

    # -- Registry / session setup -------------------------------------------------

    def _build_registry(self) -> None:
        """Build the keyword map exactly as the normal runner does (RunnerFactory)."""
        keywords = build_keywords(self.session)
        self.keyword_map = keywords.keyword_map
        self._action_keyword = keywords.action_keyword

    # -- Keyword introspection (for autocomplete + ghost text) --------------------

    def keyword_names(self) -> List[str]:
        """Sorted list of available keyword names (snake_case), live from the registry."""
        return sorted(self.keyword_map.keys())

    def keyword_signature(self, func_name: str) -> Optional[str]:
        """Return a ghost-text parameter hint, e.g. ``press_element <element> [repeat]``.

        Required parameters are shown as ``<name>``, optional ones as ``[name]``.
        """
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

    # -- Element loading (lazy) ---------------------------------------------------

    def _iter_element_files(self) -> Iterator[Tuple[str, str]]:
        """Yield ``(path, lowercased_name)`` for every CSV/YAML under the project."""
        for root, _dirs, files in os.walk(self.folder_path):
            for fname in files:
                lname = fname.lower()
                if lname.endswith((".csv", ".yml", ".yaml")):
                    yield os.path.join(root, fname), lname

    @staticmethod
    def _merge_elements(reader: DataReader, path: str, elements: ElementData) -> None:
        """Merge the elements parsed from ``path`` into ``elements`` (dedup per name)."""
        for name, values in reader.read_elements(path).items():
            for value in values:
                existing = elements.get_element(name) or []
                if value not in existing:
                    elements.add_element(name, value)

    def ensure_elements_loaded(self) -> None:
        """Load named elements from the project on first use (not eagerly at startup)."""
        if self._elements_loaded:
            return
        csv_reader = CSVDataReader()
        yaml_reader = YAMLDataReader()
        elements = self.session.elements if self.session.elements is not None else ElementData()
        for path, lname in self._iter_element_files():
            try:
                if "elements" not in identify_file_content(path):
                    continue
                reader = csv_reader if lname.endswith(".csv") else yaml_reader
                self._merge_elements(reader, path, elements)
            except Exception as exc:  # pragma: no cover - defensive
                internal_logger.debug("Failed to load elements from %s: %s", path, exc)
        self.session.elements = elements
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

    # -- Keyword execution --------------------------------------------------------

    def run_keyword(self, raw: str) -> ActionResult:
        """Execute one keyword call and record it. Blocking: callers run this off the UI thread.

        Mirrors the batch runner's parameter handling: bare ``${element}`` positional
        arguments expand into fallback candidates tried in order, ``key=value`` tokens
        become keyword arguments.
        """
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
            guessed = " ".join(tokens[:2])
            return ActionResult(
                raw=raw,
                keyword=guessed,
                status=ActionStatus.FAIL,
                message=self._unknown_keyword_message(guessed),
            )

        method = self.keyword_map[func_name]

        try:
            param_candidates = step_candidates(method, params, self._session_elements(), _undefined_element)
        except OpticsError as exc:
            try:
                secret = self._typing_and_secret(method, func_name, params)[1]
            except OpticsError:
                return self._never_ran(raw, func_name, params, exc, start, hidden=self._typed_value(method, func_name, params))
            return self._never_ran(raw, func_name, params, exc, start, secret=secret)

        if self._action_keyword is not None:
            self._action_keyword._start_popup_run()
        try:
            typing, secret = self._typing_and_secret(method, func_name, params)
        except OpticsError as unread:
            return self._never_ran(raw, func_name, params, unread, start, hidden=self._typed_value(method, func_name, params))
        with trajectory.collecting_heals() as heals:
            result = self._attempt_combos(method, param_candidates, raw, func_name, params, start)
        self._trace_typed(raw, func_name, params, result, heals, start, secret=secret)
        if result.status is ActionStatus.PASS:
            self.recorded.append((func_name, self._redact_typed_secret(method, func_name, params, typing, secret)))
            self.saved = False
            result.recorded = True
        return result

    def _match_keyword(self, tokens: List[str]) -> Tuple[Optional[str], List[str]]:
        """Resolve the leading tokens to a keyword in ``self.keyword_map``.

        Longest match first, so both the CSV display form (``Launch App url``)
        and snake_case (``launch_app url``) resolve: each leading token span is
        underscore-joined and lowercased before lookup, and the remaining
        tokens become the parameter list.
        """
        for count in range(len(tokens), 0, -1):
            candidate = "_".join(tokens[:count]).lower()
            if candidate in self.keyword_map:
                return candidate, tokens[count:]
        return None, []

    def _unknown_keyword_message(self, guessed: str) -> str:
        """Actionable unknown-keyword text, plus the closest real keyword when one exists.

        The input is normalised exactly like :meth:`_match_keyword` normalises tokens
        before lookup, so ``Launch App`` and ``launch app`` suggest ``launch_app``.
        """
        normalized = "_".join(guessed.split()).lower()
        matches = difflib.get_close_matches(normalized, self.keyword_map.keys(), n=1, cutoff=0.6)
        suggestion = f" Did you mean '{matches[0]}'?" if matches else ""
        return (
            f"Unknown keyword: '{guessed}'. Keywords use snake_case — "
            f"run `optics list` (e.g. launch_app, validate_element).{suggestion}"
        )

    def _signature_hint_message(self, func_name: str) -> str:
        """Friendly usage message for a call whose args wouldn't bind (ValueError/TypeError).

        Shows the same ``<required> [optional]`` shape the completion popup uses
        (:meth:`keyword_signature`), so a mistyped call reads as a usage problem
        instead of an interpreter crash.
        """
        signature = self.keyword_signature(func_name)
        expected = signature.split(" ", 1)[1] if signature else None
        expected_part = f"expected {expected} — " if expected else ""
        return (
            f"Couldn't run '{func_name}': {expected_part}"
            "check `optics list` or Tab-complete for the signature."
        )

    def _run_single_combo(self, method: Callable[..., Any], combo: Tuple[str, ...]) -> tuple[Any, str | None]:
        """Run one combination; returns its value and strategy, raising E0401 for an error logged without a raise."""
        with keyword_outcome.capture() as outcome:
            positional, keywords = step_arguments(method, combo, self._session_elements(), _undefined_element)
            value = method(*positional, **keywords)
        if outcome.silent is not None:
            raise OpticsError(Code.E0401, message=outcome.silent)
        return value, outcome.strategy

    def _attempt_combos(
        self, method: Callable[..., Any], param_candidates: List[List[str]],
        raw: str, func_name: str, params: List[str], start: float,
    ) -> ActionResult:
        """Try the fallback combinations in order; return the first success."""
        self.ensure_elements_loaded()
        try:
            value, strategy = fallback.run(param_candidates, partial(self._run_single_combo, method), f"'{func_name}'")
        # Surfaced to the user, never crashes the controller.
        except Exception as exc:  # noqa: BLE001
            return ActionResult(
                raw=raw,
                keyword=func_name,
                params=params,
                status=ActionStatus.FAIL,
                elapsed=time.time() - start,
                message=self._failure_message(func_name, exc),
                error=exc,
            )
        return ActionResult(
            raw=raw,
            keyword=func_name,
            params=params,
            status=ActionStatus.PASS,
            elapsed=time.time() - start,
            strategy=strategy,
            value=value,
        )

    def _failure_message(self, func_name: str, exc: Exception) -> str:
        if isinstance(exc, (TypeError, ValueError)):
            internal_logger.debug("'%s' failed with %s: %s", func_name, type(exc).__name__, exc)
            return self._signature_hint_message(func_name)
        return self._format_error(exc)

    def _agent_call(self, keyword: str, params: dict[str, Value]) -> tuple[Any, str | None]:
        """Run one agent call as ``name=value`` params, each list a fallback; returns its value and strategy."""
        method = self.keyword_map[keyword]
        values = [v for v in params.values() if not isinstance(v, list)]
        expanded = iter(step_candidates(method, values, self._session_elements(), _undefined_element))
        candidates = [
            [f"{name}={v}" for v in (value if isinstance(value, list) else next(expanded))]
            for name, value in params.items()
        ]
        result = self._attempt_combos(method, candidates, keyword, keyword, [], time.time())
        if result.error is not None:
            raise result.error
        return result.value, result.strategy

    def _typing_and_secret(self, method: Callable[..., Any], func_name: str, params: list[str]) -> tuple[Typing, str]:
        """The step's typing, and the raw value it types into a secret field.

        That value, and each value held by a ``${name}`` it fills into a secret field, is masked in every later log
        line and everywhere in the trajectory; the step itself keeps the reference.
        """
        typing = self._typing(method, func_name, params)
        secret = self._typed_secret(func_name, typing)
        for value in filter(None, (secret, *self._referenced_secrets(func_name, typing))):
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
        value_param = TYPED_VALUE_PARAMS.get(func_name, "")
        try:
            typed = {value_param, "element"} & inspect.signature(method).parameters.keys()
            bound = bind(method, params, hidden=True) if typed else {}
        except ValueError:
            return {}, None, None
        element = str(bound.get("element", ""))
        var = utils.whole_var_name(element) or ""
        locators = (self.session.elements.get_element(var) if var and self.session.elements else None) or [element]
        named = (None, None, (var, *locators)) if element else None
        if not bound.get(value_param):
            return bound, named, None
        row, snap, raws = self._focus.into(named, self._screen)
        return bound, named, (row, snap or self._screen(), raws)

    def _typed_secret(self, func_name: str, typing: Typing) -> str:
        """The raw value the step types into a secret field, else empty."""
        bound, _, into = typing
        value = str(bound.get(TYPED_VALUE_PARAMS.get(func_name, ""), ""))
        return value if into is not None and typed_secret(into, value, self._session_elements().elements) else ""

    def _referenced_secrets(self, func_name: str, typing: Typing) -> list[str]:
        """The values of the ``${name}`` the step fills into a secret field, else none."""
        bound, _, into = typing
        name = utils.whole_var_name(str(bound.get(TYPED_VALUE_PARAMS.get(func_name, ""), "")))
        if into is None or not name:
            return []
        values = (utils.strip_sensitive_prefix(value) for value in self._session_elements().elements.get(name, ()))
        return [value for value in values if typed_secret(into, value)]

    def _redact_typed_secret(
        self, method: Callable[..., Any], func_name: str, params: list[str], typing: Typing, secret: str,
    ) -> list[str]:
        """``params`` with a raw value typed into a secret field moved to a secret element."""
        bound, named, into = typing
        self._focus.moved(func_name, named)
        if into is None or not secret:
            return params
        elements = self._session_elements().elements
        name = secret_element(elements, self._secret_names, secret_hint(into), secret, {n.lower() for n in elements})
        self._agent_elements.add(name)
        return runner_params(method, {**bound, TYPED_VALUE_PARAMS[func_name]: "${" + name + "}"})

    def _screen(self) -> Snapshot:
        return RefTable().snapshot(read_screen(self._action_keyword) or [])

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

    # -- Recording / save ---------------------------------------------------------

    def save(
        self,
        test_case: str,
        module_name: str,
        *,
        allow_append: bool = False,
    ) -> SaveResult:
        """Persist the recorded actions to the project's standard CSV files.

        Appends to three fixed-name files so a session can build up a test suite one
        module at a time: ``modules/modules.csv`` (the recorded keywords as one module
        named ``module_name``), ``test_cases/test_cases.csv`` (a ``(test_case,
        module_name)`` row), and the project's elements CSV. Elements go into an
        existing elements file when one is tracked anywhere in the project (the
        scaffolds keep it at ``test_data/elements.csv``) — only names not already
        present are merged in; with no elements CSV anywhere, a header-only
        ``elements/elements.csv`` stub is created as before.

        Session artifacts are copied to ``execution_output/<module_name>/``.

        Raises :class:`SaveConflictError` if ``module_name`` or ``test_case`` already
        exists and ``allow_append`` is ``False``; with ``allow_append=True`` the new
        rows are merged in. On success the recording buffer is cleared.
        """
        if not self.recorded:
            raise OpticsError(Code.E0501, message="Nothing recorded to save")
        tc = self._sanitize_name(test_case)
        if not tc:
            raise OpticsError(Code.E0501, message=f"Invalid test case name: {test_case!r}")
        mod = self._sanitize_name(module_name)
        if not mod:
            raise OpticsError(Code.E0501, message=f"Invalid module name: {module_name!r}")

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

        # One module per /save; clear the buffer for the next one.
        self.recorded = []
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

    @staticmethod
    def _sanitize_name(name: str) -> str:
        """Strip anything outside ``[A-Za-z0-9_ -]`` and surrounding whitespace."""
        return re.sub(r"[^A-Za-z0-9_ -]", "", name).strip()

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
        """Append a ``(test_case, module_name)`` step, skipping an exact duplicate row."""
        rows = [{"test_case": row.get("test_case", ""), "test_step": step} for row in self._read_rows(path) for step in test_steps(row)]
        existing_pairs = {
            ((row.get("test_case") or "").strip(), (row.get("test_step") or "").strip())
            for row in rows
        }
        if (test_case, module_name) not in existing_pairs:
            rows.append({"test_case": test_case, "test_step": module_name})
        self._write_rows(path, ["test_case", "test_step"], rows)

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
        """Path of an existing elements CSV under the project, or None.

        Content-header based discovery (an ``element_name``/``element_id``
        header), mirroring :func:`optics_framework.helper.execute.find_files`.
        ``test_data/elements.csv`` — the scaffold convention — wins when present,
        otherwise the lexicographically first match keeps the choice deterministic.
        """
        matches: List[str] = []
        for root, _dirs, files in os.walk(self.folder_path):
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
        """Element names already tracked in ``path``, lowercased.

        Column matching is case-insensitive too, so files headed
        ``Element_Name`` (the samples) and ``element_name`` both work.
        """
        names: set[str] = set()
        for row in self._read_rows(path):
            for key, value in row.items():
                if key is not None and key.strip().lower() == "element_name":
                    name = (value or "").strip()
                    if name:
                        names.add(name.lower())
        return names

    def _append_new_elements(self, path: str, only: Optional[set[str]] = None) -> None:
        """Append session element rows missing from ``path`` (never duplicates).

        Dedupe is case-insensitive on element name; rows are appended verbatim
        so the file's existing content, column layout, and line endings stay
        intact. A missing trailing newline on the last row is repaired before
        appending so the first new row doesn't glue onto it.
        """
        elements = self.session.elements
        if elements is None or not elements.elements:
            return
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

    # -- Devices ------------------------------------------------------------------

    def _enabled_driver_caps(self) -> Optional[Dict[str, Any]]:
        """Capabilities dict of the (single) enabled driver source, if any."""
        for item in self.config.driver_sources:
            for _name, details in item.items():
                if details.enabled:
                    return details.capabilities
        return None

    def _enabled_driver_name(self) -> str:
        """Name of the enabled driver source (e.g. ``appium``/``selenium``/``playwright``).

        ``_compose_config`` guarantees exactly one is enabled; ``unknown`` is a defensive
        fallback that should not occur in practice.
        """
        drivers = _enabled_drivers(self.config)
        return drivers[0] if drivers else "unknown"

    def _get_target_id_from_config(self) -> Optional[str]:
        """A driver-appropriate target identifier from the enabled driver's capabilities.

        appium -> device udid/name; selenium -> browser name/URL; playwright -> browser
        engine; ble -> dongle USB serial / port. Returns ``None`` when nothing identifying
        is configured.
        """
        caps = self._enabled_driver_caps() or {}
        if self.driver_type == "appium":
            for key in ("udid", "deviceName", "deviceUDID"):
                if caps.get(key):
                    return str(caps[key])
        elif self.driver_type == "selenium":
            return caps.get("browserName") or caps.get("browserURL")
        elif self.driver_type == "playwright":
            return caps.get("browser")
        elif self.driver_type == "ble":
            return caps.get("serial") or caps.get("port") or caps.get("platform")
        return None

    def active_target(self) -> str:
        """Human-readable label of the live target for the status bar.

        e.g. ``appium:emulator-5554``, ``playwright:chromium``, ``selenium:chrome``.
        """
        label = self.active_target_label
        if label:
            return f"{self.driver_type}:{label}"
        return self.driver_type or "unknown"

    def supports_device_switching(self) -> bool:
        """True for Appium sessions (Android or iOS) — devices are targeted by ``udid``.

        The ``/device`` picker lists all connected Android (``adb``) and iOS
        (``idevice_id``) devices, and switching rebuilds the session with the chosen
        ``udid``. Non-Appium drivers (selenium/playwright) have no device concept.
        """
        return self.driver_type == "appium"

    def supports_adb_hotplug(self) -> bool:
        """True only for Android Appium — gates the ``adb`` hot-plug auto-init monitor.

        Hot-plug auto-init polls ``adb`` and only makes sense for Android; iOS devices
        are still listed/switchable via :meth:`list_devices` and ``/device``.
        """
        if self.driver_type != "appium":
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
        """Connected iOS device UDIDs via ``idevice_id -l`` (libimobiledevice).

        Best effort: returns ``[]`` when the tool isn't installed or no device is
        attached. ``idevice_id -l`` prints one UDID per line; we take the first token
        of each line so an optional ``(USB)``/``(Network)`` suffix is tolerated.
        """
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
        """All connected mobile devices as ``(udid, platform)`` pairs.

        Combines Android (``adb``) and iOS (``idevice_id``); ``platform`` is
        ``"android"`` or ``"ios"``. Best effort — a missing tool contributes nothing.
        """
        devices: List[Tuple[str, str]] = [
            (serial, "android") for serial in LiveController.list_android_devices()
        ]
        devices.extend((udid, "ios") for udid in LiveController.list_ios_devices())
        return devices

    def switch_device(self, udid: str) -> None:
        """Switch the active device by rebuilding the session with the chosen ``udid``.

        Appium only (Android or iOS); web drivers (selenium/playwright) have no device
        concept. The picked device must match the session's configured platform — picking
        a cross-platform device surfaces a clear session-rebuild failure rather than a crash.
        """
        if not self.supports_device_switching():
            raise OpticsError(
                Code.E0501,
                message=(
                    f"Device switching is available for Appium sessions only; "
                    f"this session uses {self.driver_type}."
                ),
            )
        caps = self._enabled_driver_caps()
        if caps is not None:
            caps["udid"] = udid
            caps["deviceName"] = udid
        existing_elements, existing_modules = self.session.elements, self.session.modules
        self.manager.terminate_session(self.session_id)
        self.session_id = self.manager.create_session(
            self.config,
            None,
            existing_modules,
            existing_elements if existing_elements is not None else ElementData(),
            ApiData(),
            self.templates,
        )
        session = self.manager.get_session(self.session_id)
        if session is None:  # pragma: no cover - defensive
            raise OpticsError(Code.E0702, message="Failed to rebuild session for device switch")
        self.session = session
        self._build_registry()
        self.active_target_label = udid

    # -- Screenshot ---------------------------------------------------------------

    def capture_screenshot(self) -> str:
        """Capture the current device screen to a JPG and return the file path.

        Goes to a persistent ``screenshots/`` folder under the project (not the
        tempdir used for framework auto-artifacts) because ``/screenshot`` is an
        explicit user action — they expect the file to survive ``/quit``.
        """
        if self._action_keyword is None:  # pragma: no cover - defensive
            raise OpticsError(Code.E0303, message="Screenshot capture unavailable")
        image = self._action_keyword.strategy_manager.capture_screenshot()
        output_dir = os.path.join(self.folder_path, "screenshots")
        os.makedirs(output_dir, exist_ok=True)
        name = "live_capture"
        timestamp = datetime.now().astimezone().strftime("%Y-%m-%dT%H-%M-%S-%f")
        utils.save_screenshot(image, name, output_dir=output_dir, time_stamp=timestamp)
        sanitized = re.sub(r"[^a-zA-Z0-9\s_]", "", name)
        return os.path.join(output_dir, f"{timestamp}-{sanitized}.jpg")

    def screenshot_png_bytes(self) -> bytes:
        """Capture the current screen as encoded PNG bytes (for the LLM); no file side-effect.

        Delegates to ``StrategyManager.capture_screenshot_bytes()`` so the native
        fast path (when a backend supports it) and the numpy fallback are chosen
        driver-agnostically.
        """
        if self._action_keyword is None:  # pragma: no cover - defensive
            raise OpticsError(Code.E0303, message="Screenshot capture unavailable")
        return self._action_keyword.strategy_manager.capture_screenshot_bytes()

    # -- Natural-language mode ----------------------------------------------------

    def natural_language_available(self) -> bool:
        """True if an LLM engine is enabled in config (an ``llm_models`` entry).

        Instantiation errors (missing engine extra, bad credentials) are not probed
        here — they surface with an actionable message in :meth:`run_natural_language`.
        """
        if self._nl_available is None:
            self._nl_available = _has_enabled(self.session.config.llm_models)
        return self._nl_available

    def page_source(self) -> Optional[str]:
        """Condensed UI hierarchy of the current screen (stripped page source).

        Best-effort: returns ``None`` when the active element sources don't expose a
        page source (e.g. a screenshot-only or unsupported driver). Fed to the LLM
        alongside the screenshot so it can pick exact texts/ids and read element bounds.
        """
        if self._action_keyword is None:  # pragma: no cover - defensive
            return None
        try:
            result = self._action_keyword.strategy_manager.capture_pagesource()
        except OpticsError as exc:
            internal_logger.debug("Page source unavailable: %s", exc)
            return None
        if not result:
            return None
        xml_source = result[0]
        return utils.strip_page_source(xml_source) or None

    def screen_elements(self, png: bytes) -> Optional[List[dict]]:
        """Compact interactive elements for the current screen, with bounds scaled against ``png``."""
        return read_screen(self._action_keyword, png)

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
        )
        return self._nl_agent

    def _escalation_llm(self, llm: Any, model: str) -> Any | None:
        """The first enabled engine rebuilt with ``model``; built directly because the factory caches one instance per engine."""
        if not model:
            return None
        entry = next(
            (details for item in self.config.llm_models for _name, details in item.items() if details.enabled),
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
        """Translate a natural-language instruction into keyword calls (ReAct loop).

        Blocking — callers run this off the UI thread. ``on_step`` is invoked per agent
        step (thinking lines, executed keyword results and notes). Recording is
        commit-on-done: the buffered steps, and the elements the agent named, are kept only
        when the instruction ends done (verified or not), so an incomplete run never
        pollutes ``/save``. AI self-heal is off during the run.
        """
        start = time.time()
        instruction = instruction.strip()
        if not instruction:
            return NLSummary(instruction, NLRunStatus.FAIL, 0, 0.0, "Empty instruction")

        try:
            agent = self._get_nl_agent()
        except OpticsError as exc:
            self._trace_instruction(instruction, start, [], f"failed: {self._format_error(exc)}")
            return NLSummary(instruction, NLRunStatus.FAIL, 0, time.time() - start, self._format_error(exc))

        heal = self._action_keyword.ai_self_heal_enabled
        self._action_keyword.ai_self_heal_enabled = False
        seen: List[AgentStep] = []

        def emit(step: AgentStep) -> None:
            if all(step is not kept for kept in seen):
                seen.append(step)
            self._emit_nl_step(step, on_step)

        try:
            result: AgentResult = agent.run(instruction, on_step=emit, should_abort=should_abort)
        except Exception as exc:  # noqa: BLE001 - never crash the controller
            self._trace_instruction(instruction, start, seen, f"failed: {type(exc).__name__}: {exc}")
            return NLSummary(
                instruction, NLRunStatus.FAIL, 0, time.time() - start, f"{type(exc).__name__}: {exc}"
            )
        finally:
            self._action_keyword.ai_self_heal_enabled = heal
            self._focus = Focus()

        self._trace_instruction(instruction, start, result.steps, f"{result.status}: {result.message or ''}".strip(": "))
        if result.status in ("done", "done_unverified"):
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
            if name.lower() in {n.lower() for n in session}:
                new = element_name(Row("", name, "", ()), {n.lower() for n in [*session, *result.elements]})
                steps = [(keyword, [t.replace(f"${{{name}}}", f"${{{new}}}") for t in tokens]) for keyword, tokens in steps]
            session[new] = values
            self._agent_elements.add(new)
            if name in result.secrets:
                self._secret_names.add(new)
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
        marked ``@:`` value is masked whole in this step, since the log masking stops at a space and skips a short
        one. A keyword that never ran has no tool call.
        """
        mask = secret or hidden
        marked = [value for value in map(_marked_value, params) if value]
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
            lines.append(f"result: {result.value}")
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
        for name, values in self.session.elements.elements.items():
            if name.strip().lower() not in present and (only is None or name in only):
                yield from ((name, REDACTED if name in self._secret_names else value) for value in values)

    # -- Teardown -----------------------------------------------------------------

    def teardown(self) -> None:
        """Run the framework's normal session teardown.

        The per-session screenshots dir (``screenshots/session_<stamp>/``) is **kept** so
        the visual record of every keyword survives ``/quit``; it is only removed when
        empty (no screenshots were captured this session) to avoid leaving stray folders.
        """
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
    """Detach console log handlers and mute noisy library loggers.

    This is the *Python-side* silencer. It is necessary but **not sufficient** for
    a corruption-free TUI: C-extension libraries (opencv, PIL, Appium child
    processes) and Python's own ``logging.lastResort`` can still bypass this and
    write directly to fd 2. The fd-level redirect (:func:`_redirect_stderr_fd`)
    is what makes the UI bulletproof; this layer just keeps the redirect log clean.
    """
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
    """Redirect fd 2 (stderr) to a file so nothing can corrupt the full-screen UI.

    Why this is the right hammer: prompt_toolkit owns stdout (the alternate screen
    buffer) and renders incrementally — it assumes the cursor is where it left it.
    Any rogue byte written to the terminal between renders desynchronises that
    model, leaving half-erased entries and a status bar that drifts offscreen.

    Patching ``sys.stderr`` alone isn't enough: C extensions (opencv, PIL), child
    processes started by drivers, and Python's own ``logging.lastResort`` can all
    write straight to fd 2. ``os.dup2`` redirects at the kernel level, catching
    everything. Restored on exit so post-quit output (teardown messages, tracebacks
    from a crashed TUI) lands on the real terminal.
    """
    try:
        real_stderr_fd = sys.stderr.fileno()
    except (AttributeError, OSError):
        # sys.stderr is already a non-fd stream (e.g. test harness, embedded host).
        # Best we can do is the Python-level swap; UI corruption from C extensions
        # is no longer possible because there's nothing to dup, but it's also no
        # longer our concern.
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
    """Entry point for the ``optics live`` command: open the interactive session.

    The folder defaults to the current directory, but a ``config.yaml`` is required:
    it must declare exactly one enabled driver (appium/selenium/playwright/…) and at
    least one enabled element source. The driver comes entirely from the config, so the
    same live flow works for android, web, iOS, TV, etc. A missing or invalid config
    fails with a clear message (no auto-defaults).
    """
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
