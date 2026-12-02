from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Optional, Any, Tuple, Callable, List
import ast
import itertools
import operator
import os
import re
from urllib.parse import urlparse, parse_qsl, urljoin
import os.path
from datetime import date, datetime, timedelta, timezone
from functools import wraps
import json
from io import StringIO
import requests
from optics_framework.common.config_handler import ConfigHandler
from optics_framework.common.utils import parse_json
from optics_framework.common.logging_config import MIN_SECRET_LENGTH, internal_logger, execution_logger, is_secret_name, register_secret, use_secrets
from optics_framework.common.session_manager import Session
from optics_framework.common.models import ApiCollection, ApiData, ApiDefinition, ElementData
from optics_framework.common.caller_policy import open_api_session, refuse_private_target, refuse_server_read, url_origin
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common import test_context
from optics_framework.common.device_checks import judge
from optics_framework.common import api_schema, expression, fallback, http_secrets, utils
from optics_framework.common.runner.step_params import (
    bind_params, checked_args_in_dry_run, checked_in_dry_run, defines_variables, dry_run_warning, renamed_params, resolve_scalar_param,
    resolves_names, runs_module, step_arguments, step_candidates,
)
import time

# Read Data is the only user, and the CLI imports this module for every command.
pd = utils.LazyModule("pandas")

NO_SESSION_PRESENT = "Session is None after ensure_session call."
NO_SESSION_ELEMENT_PRESENT = "Session elements is not an ElementData instance or is None."
ENV_SOURCE_PREFIX = "ENV:"
ENV_MAX_LOOP_ITERATIONS = "OPTICS_MAX_LOOP_ITERATIONS"
DEFAULT_MAX_LOOP_ITERATIONS = 1000
DEFAULT_API_TIMEOUT_S = 30
HAR_HEADER = b'{"log": {"version": "1.2", "creator": {"name": "Optics Framework", "version": "1.0"}, "entries": [\n'
HAR_TRAILER = b"\n]}}\n"
# Subtypes that hold several JSON texts, one per line or record, so the body as a whole is not one JSON text.
JSON_SEQUENCE_SUBTYPES = frozenset({"x-ndjson", "ndjson", "jsonl", "json-seq"})
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
DEFAULT_MEDIA_TYPE = "application/json"
_SENSITIVE_API_HEADERS = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api-key",
    "x-auth-token",
    "x-zosmf-csrf-header",
})


def _redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        k: ("***" if k.lower() in _SENSITIVE_API_HEADERS else v)
        for k, v in headers.items()
    }


def _request_refs(data: Any) -> Iterator[utils.VarRef]:
    """Each ``${name}`` in the strings ``FlowControl._resolve_placeholders`` resolves: ``data`` itself, and the values of its dicts and lists."""
    if isinstance(data, str):
        yield from utils.var_refs(data)
    elif isinstance(data, dict):
        for value in data.values():
            yield from _request_refs(value)
    elif isinstance(data, list):
        for item in data:
            yield from _request_refs(item)


def _merge_headers(*sources: Mapping[str, Any]) -> dict[str, Any]:
    """Merge header maps case-insensitively, so a later source replaces an earlier Content-Type of any case.

    A plain dict merge keeps both spellings, and requests then sends the later value while body classification
    reads the earlier one.
    """
    merged: dict[str, Any] = {}
    for source in sources:
        for name, value in source.items():
            for earlier in [key for key in merged if key.lower() == name.lower()]:
                del merged[earlier]
            merged[name] = value
    return merged


def _content_type_params(content_type: str) -> list[str]:
    """The ``;``-separated parts of a Content-Type, keeping a quoted value whole."""
    parts: list[str] = []
    current: list[str] = []
    quoted = escaped = False
    for char in content_type:
        if escaped:
            escaped = False
        elif quoted and char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif char == ";" and not quoted:
            parts.append("".join(current))
            current = []
            continue
        current.append(char)
    parts.append("".join(current))
    return parts


def _param_value(value: str) -> str:
    """A parameter's value without its quotes, with a quoted-string's backslash escapes resolved."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return re.sub(r"\\(.)", r"\1", value[1:-1])
    return value


def _declared_charset(headers: Mapping[str, str]) -> str:
    """The charset a Content-Type declares, or UTF-8."""
    for part in _content_type_params(FlowControl._content_type(headers))[1:]:
        name, _, value = part.partition("=")
        if name.strip().lower() == "charset" and (charset := _param_value(value).strip()):
            return charset
    return "utf-8"


def _body_bytes(body: str, headers: Mapping[str, str]) -> bytes:
    """A body's text as the request sends it: JSON in UTF-8 (RFC 8259), other text in the charset its Content-Type declares."""
    charset = FlowControl._body_charset(headers)
    try:
        return body.encode(charset)
    except LookupError as e:
        raise OpticsError(Code.E0503, message=f"Content-Type names an unknown charset '{charset}'.") from e
    except UnicodeError as e:  # a codec may fail with more than UnicodeEncodeError, as 'undefined' does
        raise OpticsError(Code.E0503, message=f"The request body cannot be encoded as '{charset}'.") from e


# A leading zero marks an id or a code ("007"), not a number.
_NUMBER = re.compile(r"[+-]?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?")
# How Evaluate stores a false result it does not store as a number.
_FALSE_TEXTS = frozenset({"", "False", "None", "[]", "{}", "()"})


def _as_number(text: str) -> int | float | None:
    """A whole number stays an int: a float rounds one past 2**53. Past int()'s digit limit it stays text."""
    match = _NUMBER.fullmatch(text)
    if match is None:
        return None
    try:
        return float(text) if match.group(2) or match.group(3) else int(text)
    except ValueError:
        return None


def _aliased_condition(cond: str) -> tuple[str, dict[str, utils.VarRef]]:
    """``cond`` with each ``${var}`` as a name it does not use, as a run evaluates it, and the variable each such name stands for."""
    taken = set(re.findall(r"\w+", cond))
    aliases = (alias for alias in (f"_var_{n}" for n in itertools.count()) if alias not in taken)
    variables: dict[str, utils.VarRef] = {}

    def replacer(ref: utils.VarRef) -> str:
        alias = next(aliases)
        variables[alias] = ref
        return alias

    return utils.substitute_vars(cond, replacer), variables


def _names_in(source: str) -> set[str]:
    """The names a condition reads; a condition that is too long, too deep or does not parse is left for the evaluator to refuse."""
    if len(source) > expression.MAX_CHARS:
        return set(re.findall(r"\w+", source))
    try:
        return {node.id for node in ast.walk(ast.parse(source.strip(), mode="eval")) if isinstance(node, ast.Name)}
    except (SyntaxError, RecursionError, MemoryError):
        return set(re.findall(r"\w+", source))


def _by_number_with_numbers(compare: Callable[[Any, Any], bool]) -> Callable[[str, Any], bool]:
    def method(self: str, other: Any) -> bool:
        if isinstance(other, _Stored):
            other = _as_number(other) if _as_number(self) is not None and _as_number(other) is not None else str(other)
        number = _as_number(self) if isinstance(other, (int, float)) and not isinstance(other, bool) else None
        return compare(str(self) if number is None else number, other)
    return method


class _Stored(str):
    """A session value in a condition: text, which compares and computes with a number, or with another value that reads as one, as the number it reads as."""

    __hash__ = str.__hash__
    __eq__ = _by_number_with_numbers(operator.eq)
    __ne__ = _by_number_with_numbers(operator.ne)
    __lt__ = _by_number_with_numbers(operator.lt)
    __le__ = _by_number_with_numbers(operator.le)
    __gt__ = _by_number_with_numbers(operator.gt)
    __ge__ = _by_number_with_numbers(operator.ge)

    @property
    def number(self) -> int | float | None:
        """What the evaluator computes with when the other operand is a number too."""
        return _as_number(self)

    def __bool__(self) -> bool:
        """False, None or an empty container, as Evaluate stores them, or a number that is zero, is false, as it is when the value is the whole condition."""
        number = _as_number(self)
        return str(self) not in _FALSE_TEXTS if number is None else bool(number)


def reads_environment(file_path: Any) -> bool:
    return isinstance(file_path, str) and file_path.startswith(ENV_SOURCE_PREFIX)


def raw_params(*indices):
    """Decorator to mark parameter indices that should remain unresolved."""

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            return func(*args, **kwargs)

        wrapper._raw_param_indices = indices  # pylint: disable=protected-access  # type: ignore[attr-defined]
        return wrapper

    return decorator


def substitutes_own_vars(func: Callable[..., Any]) -> Callable[..., Any]:
    """The keyword resolves ${name} itself, e.g. quoting it for a query, so the runner leaves it alone."""
    func._substitutes_own_vars = True  # pylint: disable=protected-access  # type: ignore[attr-defined]
    return func


def _variable_name(param: str) -> str:
    return utils.whole_var_name(param) or param.strip()


def _unwrap_var_name(param: str, tag: str, label: str) -> str:
    name = param.strip()
    if name.startswith("${") and name.endswith("}"):
        return name[2:-1].strip()
    internal_logger.warning(f"[{tag}] Expected {label} in format '${{name}}', got '{param}'. Using as is.")
    return name


def _first_param_variable(params: list[str]) -> list[str]:
    """The variable a keyword whose first param names it sets."""
    return [_variable_name(params[0])] if params else []


def _loop_variables(params: list[str]) -> list[str]:
    """The variables ``Run Loop`` sets: the first of each variable-values pair after the module; a count sets none."""
    return [_variable_name(param) for param in params[1::2]] if len(params) > 2 else []


def _every_run_condition(pairs: List[Tuple[Optional[str], Any]]) -> Optional[str]:
    """The condition every run of ``Condition`` evaluates, stripped: the first one that is not blank.

    A run skips a blank condition and reaches a later one only when those before it are false. ``None`` when every condition
    is blank, or when the first one that may not be is ``None``, a condition only the run knows.
    """
    cond = next((cond for cond, _ in pairs if cond is None or cond.strip()), None)
    return cond.strip() if cond is not None else None


def _unknown_in_expression(ref: utils.VarRef, _expression: str) -> OpticsError:
    """What ``Evaluate`` raises for a ``${name}`` in its expression that has no value."""
    return OpticsError(Code.E0702, message=f"Variable '{ref.name}' not found in elements.")


def _unknown_in_query(ref: utils.VarRef, _query: str) -> OpticsError:
    """What ``Read Data`` raises for a ``${name}`` in its query that has no value."""
    return OpticsError(Code.E0702, message=f"Variable '{ref.name.strip()}' not found in elements for query resolution.")


def _unknown_in_condition(ref: utils.VarRef) -> OpticsError:
    """What resolving a condition raises for a ``${name}`` in it that has no value."""
    return OpticsError(Code.E0702, message=f"Variable '{ref.name.strip()}' not found for condition resolution.")


def _cannot_evaluate(cond: str, error: BaseException) -> OpticsError:
    """What ``Condition`` raises for a condition it cannot evaluate."""
    return OpticsError(Code.E0403, message=f"Cannot evaluate the condition '{cond}': {plain(error)}")


def _expression(_flow: Any, written: dict[str, Any]) -> list[Any]:
    """``Evaluate`` resolves every ``${name}`` in its expression, even in a branch of it that does not count."""
    return [written.get("param2")]


def _query(_flow: Any, written: dict[str, Any]) -> list[Any]:
    """``Read Data`` resolves its query, unless an ``ENV:`` source gives one value, which it keeps without reading the query."""
    source = written.get("source")
    if not isinstance(source, str) or any(not ref.escaped for ref in utils.var_refs(source)) or reads_environment(source):
        return []
    return [written.get("query", "")]


def _first_condition(flow: Any, written: dict[str, Any]) -> list[Any]:
    """``Condition`` evaluates its first written condition on every run (``_every_run_condition``).

    A module condition resolves no names, and with ``!`` a run takes a condition it cannot evaluate as true.
    """
    pairs, _ = flow._split_condition_args(tuple(written.get("args", ())))  # pylint: disable=protected-access
    first = _every_run_condition(pairs)
    if first is None or first.startswith("!") or flow._is_module_condition(first):  # pylint: disable=protected-access
        return []
    return [first]


def _unknown_in_first_condition(ref: utils.VarRef, cond: str) -> OpticsError:
    """What every run of ``Condition`` raises for a ``${name}`` in ``cond``, its first condition, that has no value."""
    return _cannot_evaluate(cond, _unknown_in_condition(ref))


def _append_har_entry(path: str, entry: bytes) -> None:
    """Add ``entry`` to the HAR at ``path`` by rewriting only its fixed trailer, so each call costs one entry."""
    if os.path.exists(path):
        with open(path, "r+b") as f:
            end = f.seek(0, os.SEEK_END) - len(HAR_TRAILER)
            if end >= len(HAR_HEADER):
                f.seek(end)
                if f.read(len(HAR_TRAILER)) == HAR_TRAILER:
                    f.seek(end)
                    f.write(b",\n" + entry + HAR_TRAILER)
                    return
    with open(path, "wb") as f:
        f.write(HAR_HEADER + entry + HAR_TRAILER)


class StepFailed(OpticsError):
    """A step inside a module failed; ``steps`` is the path from the outermost module down to that step."""

    show_cause = False

    def __init__(self, steps: tuple[str, ...], error: BaseException):
        self.steps = steps
        self.reason = error.reason if isinstance(error, StepFailed) else plain(error)
        super().__init__(Code.E0401, message=f"{' › '.join(steps)}: {self.reason}", cause=error)

    @classmethod
    def inside(cls, module: str, step: str, error: BaseException) -> "StepFailed":
        """``error`` from ``step`` of ``module``; a nested module's path replaces the step that ran it."""
        if isinstance(error, StepFailed):
            return cls((module, *error.steps), error)
        return cls((module, step), error)


def loop_values(iterable: str, variable: str = "") -> list[Any]:
    """The values ``Run Loop`` iterates for a text iterable: a JSON list when the text starts with ``[`` and parses,
    else each value between ``|``, stripped, else the text as one value (none for empty text). With ``variable``, a
    text that starts with ``[`` but is not JSON is logged as read as text for that loop variable."""
    if iterable.lstrip().startswith("["):
        try:
            # The runner expands ${name} inside these values before they arrive, so a key may hold a secret.
            return parse_json(iterable, f"the values of '{variable}'", code=Code.E0403, show_key=False)
        except json.JSONDecodeError:
            if variable:
                internal_logger.warning(f"[RUN_LOOP] The iterable for '{variable}' starts with '[' but is not a JSON list, so it is read as text.")
    if '|' in iterable:
        return [value.strip() for value in iterable.split('|')]
    # Read Data stores a result of one row as its text, so that text is one value, not an error.
    return [iterable] if iterable else []


def _max_loop_iterations() -> int:
    """Maximum iterations a Run Loop call (including nested loops) may execute; 0 disables the cap."""
    raw = os.environ.get(ENV_MAX_LOOP_ITERATIONS, "").strip()
    if not raw:
        return DEFAULT_MAX_LOOP_ITERATIONS
    if not raw.isdigit():
        raise OpticsError(Code.E0501, f"{ENV_MAX_LOOP_ITERATIONS} must be a whole number of 0 or more, not {raw!r}")
    return int(raw)


class FlowControl:
    """Manages control flow operations (loops, conditions, data) for a session."""

    def __init__(
        self,
        session: Session,
        keyword_map: dict[str, Callable[..., Any]],
        device_keywords: frozenset[str] = frozenset(),
    ) -> None:
        self.session = session
        self.keyword_map = keyword_map
        self.device_keywords = device_keywords
        self.config_handler: ConfigHandler = self.session.config_handler
        self._loop_depth = 0
        self._loop_iterations = 0
        self._max_ms_warned: set[str] = set()

    def _check_cancelled(self) -> None:
        cancel = getattr(self.session, "cancel_event", None)
        if cancel is not None and cancel.is_set():
            raise OpticsError(Code.E0401, message="Session was stopped.")

    @contextmanager
    def _loop_scope(self):
        limit = _max_loop_iterations()
        self._loop_depth += 1
        try:
            yield limit
        finally:
            self._loop_depth -= 1
            if self._loop_depth == 0:
                self._loop_iterations = 0

    def _check_loop_budget(self, requested: int, limit: int) -> None:
        total = self._loop_iterations + requested
        if limit and total > limit:
            raise OpticsError(
                Code.E0403,
                message=f"Run Loop iteration count ({total}) exceeds the maximum of {limit} ({ENV_MAX_LOOP_ITERATIONS}).",
            )

    def _next_loop_iteration(self, limit: int) -> None:
        self._check_cancelled()
        self._loop_iterations += 1
        if limit and self._loop_iterations > limit:
            raise OpticsError(
                Code.E0403,
                message=f"Run Loop exceeded the maximum of {limit} total iterations ({ENV_MAX_LOOP_ITERATIONS}).",
            )

    @property
    def modules(self) -> Any:
        """The session's modules as they are now, so a replacement reaches a FlowControl already built."""
        return self.session.modules

    def _ensure_session(self) -> None:
        """Ensures a Session instance is set."""
        if self.session is None:
            raise OpticsError(Code.E0501, message="FlowControl.session is not set. Please assign a valid session instance before using FlowControl.")

    def _resolve_param(self, param: str) -> str:
        """Resolve ${variable} references from session.elements, always returning a scalar (first value if list)."""
        if self.session is None:
            raise OpticsError(Code.E0702, message="Session is None in resolve_param.")
        return resolve_scalar_param(self.session, param)

    def _get_validated_module_def(self, module_name: str) -> List[Tuple[str, List]]:
        """Validate session and modules, return the module definition or raise."""
        self._ensure_session()
        if self.modules is None or not hasattr(self.modules, "modules") or module_name not in self.modules.modules:
            raise OpticsError(Code.E0601, message=f"Module '{module_name}' not found in modules.")
        module_def = self.modules.get_module_definition(module_name)
        if not module_def:
            raise OpticsError(Code.E0601, message=f"No definition found for module '{module_name}'.")
        return module_def

    def _try_get_module_definition(self, keyword: str) -> Optional[Any]:
        """Return module definition for keyword if it names a module, else None."""
        if not self.modules:
            return None
        try:
            return self.modules.get_module_definition(keyword)
        except Exception:
            return None

    def _execute_nested_module(self, parent_module: str, keyword: str) -> Any:
        """Execute keyword as a nested module; raise on self-call or execution error."""
        if keyword == parent_module:
            raise OpticsError(Code.E0401, message=f"Module '{parent_module}' contains a self-call to '{keyword}'.")
        internal_logger.debug(f"Keyword '{keyword}' not found in keyword_map; invoking module '{keyword}'.")
        return self.execute_module(keyword)

    def _execute_keyword_method(
        self, method: Callable[..., Any], keyword: str, params: List[Any]
    ) -> Any:
        """Call the keyword on each value of its ``${name}`` params in turn, through the runner's fallback ladder."""
        elements = self._get_or_create_session_elements()
        params, store_as = utils.split_store_as(params)

        def attempt(combo: tuple[Any, ...]) -> Any:
            positional, named = step_arguments(method, combo, elements)
            bind_params(keyword, method, positional, named)
            execution_logger.info(f"Executing {keyword} with params: {positional} {named or ''}".rstrip())
            return utils.call_and_store(elements, method, positional, named, store_as)[0]

        return fallback.run(step_candidates(method, params, elements), attempt, f"keyword '{keyword}'")

    def _execute_single_keyword(
        self, module_name: str, keyword: str, params: List[Any]
    ) -> Any:
        """Execute one keyword: either as a mapped method or as a nested module."""
        func_name = "_".join(keyword.split()).lower()
        method = self.keyword_map.get(func_name)
        if method is not None:
            return self._execute_keyword_method(method, keyword, params)
        nested_def = self._try_get_module_definition(keyword)
        if nested_def is not None:
            return self._execute_nested_module(module_name, keyword)
        if func_name in self.device_keywords and getattr(self.session, "driver", None) is None:
            raise OpticsError(
                Code.E0104,
                message=f"'{keyword}' needs an enabled driver in config.yaml's driver_sources.",
            )
        raise OpticsError(Code.E0402, message=f"'{keyword}' is not a keyword or a module")

    @runs_module("module_name")
    def execute_module(self, module_name: str) -> List[Any]:
        """Executes a module's keywords using the session's keyword_map.

        Not exposed on the Optics SDK — session.modules is only populated by
        CSV/YAML-driven execution; SDK/Robot Framework users should call keywords
        directly or write a real function/keyword instead.

        :param module_name: The module to execute.
        :return: Results of each keyword call in the module, in order.
        """
        module_def = self._get_validated_module_def(module_name)
        results = []
        execution_logger.info(f"Executing module: {module_name}")
        for index, (keyword, params) in enumerate(module_def, 1):
            self._check_cancelled()
            try:
                with test_context.observe_nested_step(module_name, index, keyword):
                    results.append(self._execute_single_keyword(module_name, keyword, params))
            except Exception as e:
                internal_logger.error(f"Step '{keyword}' of module '{module_name}' failed: {e}")
                raise StepFailed.inside(module_name, keyword, e) from e
        return results

    def _loop_variable_names(self, args: Tuple[str, ...] | None, _deferred: frozenset[str]) -> List[str]:
        """A dry run's check of ``Run Loop``: the variables its args set; ``None``, when they do not bind, checks nothing."""
        return [] if args is None else self._loop_variables_of(args)

    def _loop_variables_of(self, args: Tuple[str, ...]) -> List[str]:
        """The variables a ``Run Loop`` with these args sets, none for a count; ``E0403`` when they are neither one count nor variable-iterable pairs."""
        if len(args) == 1:
            return []
        if not args:
            raise OpticsError(
                Code.E0403,
                message="Run Loop requires a count or at least one variable-iterable pair after the target.",
            )
        if len(args) % 2 != 0:
            raise OpticsError(Code.E0403, message="Expected an even number of arguments for variable-iterable pairs.")
        return self._parse_variable_names(args[0::2])

    @runs_module("target")
    @defines_variables(_loop_variables)
    @checked_in_dry_run("args", _loop_variable_names, written=True)
    @raw_params(1, 3, 5, 7, 9, 11, 13, 15)
    def run_loop(self, target: str, *args: str) -> List[Any]:
        """Runs a loop over a target module, either by count or with variables.

        :param target: The module name to execute in the loop.
        :param args: A single count (e.g. ``"5"``), or variable-iterable pairs
            (e.g. ``"${user}", "a|b|c"``) to iterate one value per run. An iterable is a JSON
            list (``["a", "b"]``), values separated by ``|``, or else one value.
        :return: One result list per iteration.
        """
        internal_logger.debug(f"[RUN_LOOP] Called with target={target}, args={args}")
        self._ensure_session()
        var_names = self._loop_variables_of(args)
        if len(args) == 1:
            internal_logger.debug(f"[RUN_LOOP] Looping by count: {args[0]}")
            return self._loop_by_count(target, self._resolve_param(args[0]))
        internal_logger.debug(f"[RUN_LOOP] Looping with variables: {args}")
        return self._loop_with_variables(target, var_names, args)

    def _loop_by_count(self, target: str, count_str: str) -> List[Any]:
        """Runs a loop a specified number of times."""
        internal_logger.debug(f"[_LOOP_BY_COUNT] target={target}, count_str={count_str}")
        try:
            iterations = int(count_str)
            if iterations < 1:
                raise OpticsError(Code.E0403, message="Iteration count must be at least 1.")
        except ValueError as e:
            if str(e) == "Iteration count must be at least 1.":
                raise
            internal_logger.error(f"[_LOOP_BY_COUNT] Invalid count_str: {count_str}")
            raise OpticsError(Code.E0403, message=f"Expected an integer for loop count, got '{count_str}'.")

        results = []
        with self._loop_scope() as limit:
            self._check_loop_budget(iterations, limit)
            for i in range(iterations):
                self._next_loop_iteration(limit)
                internal_logger.debug(f"[_LOOP_BY_COUNT] Iteration {i + 1} of {iterations} for target '{target}'")
                result = self.execute_module(target)
                results.append(result)
        internal_logger.debug(f"[_LOOP_BY_COUNT] Completed {iterations} iterations for target '{target}'")
        return results

    def _loop_with_variables(self, target: str, var_names: List[str], args: Tuple[str, ...]) -> List[Any]:
        """Runs a loop with variable-iterable pairs."""
        internal_logger.debug(f"[_LOOP_WITH_VARIABLES] target={target}, args={args}")
        variables = args[0::2]
        iterables = args[1::2]
        internal_logger.debug(f"[_LOOP_WITH_VARIABLES] variables={variables}, iterables={iterables}")
        parsed_iterables = self._parse_iterables(variables, iterables)
        min_length = min(len(lst) for lst in parsed_iterables)
        internal_logger.debug(f"[_LOOP_WITH_VARIABLES] min_length={min_length}, var_names={var_names}")
        runner_elements = self._get_or_create_session_elements()

        results = []
        with self._loop_scope() as limit:
            self._check_loop_budget(min_length, limit)
            for i in range(min_length):
                self._next_loop_iteration(limit)
                internal_logger.debug(f"[_LOOP_WITH_VARIABLES] Iteration {i + 1} of {min_length}")
                for var_name, iterable_values in zip(var_names, parsed_iterables):
                    value = iterable_values[i]
                    internal_logger.debug(f"[_LOOP_WITH_VARIABLES] Setting {var_name} = {value}")
                    runner_elements.remove_element(var_name)
                    runner_elements.add_element(var_name, value)
                internal_logger.debug(f"[_LOOP_WITH_VARIABLES] Executing target '{target}'")
                result = self.execute_module(target)
                results.append(result)
        internal_logger.debug(f"[_LOOP_WITH_VARIABLES] Completed {min_length} iterations for target '{target}'")
        return results

    def _parse_variable_names(self, variables: Tuple[str, ...]) -> List[str]:
        """Extracts and cleans variable names from the input tuple."""
        var_names = []
        for variable in variables:
            if not isinstance(variable, str) or not variable.strip():
                raise OpticsError(Code.E0403, message=f"Invalid variable name: {variable}")
            var_name = _unwrap_var_name(variable, "RUN LOOP", "variable")
            if not var_name:
                raise OpticsError(Code.E0403, message="Loop variable name must not be empty.")
            if var_name in var_names:
                raise OpticsError(Code.E0403, message=f"Loop variable '{var_name}' is supplied more than once.")
            var_names.append(var_name)
        return var_names

    def _parse_iterables(
        self, variables: Tuple[str, ...], iterables: Tuple[str, ...]
    ) -> List[List[Any]]:
        """Parses iterables into lists, handling JSON strings and validating input."""
        parsed_iterables = []
        for i, iterable in enumerate(iterables):
            parsed = self._parse_single_iterable(iterable, variables[i])
            if not parsed:
                raise OpticsError(Code.E0403, message=f"Iterable for variable '{variables[i]}' is empty.")
            parsed_iterables.append(parsed)
        return parsed_iterables

    def _parse_single_iterable(self, iterable: Any, variable: str) -> List[Any]:
        """Parses a single iterable: a JSON list, pipe-separated values, a list, or else one value."""
        if isinstance(iterable, str):
            return loop_values(iterable, variable)
        elif isinstance(iterable, list):
            # Handle case where we get a list with a single string that contains pipe-separated values
            if len(iterable) == 1 and isinstance(iterable[0], str) and '|' in iterable[0]:
                values = [value.strip() for value in iterable[0].split('|')]
                return values
            return iterable
        else:
            raise OpticsError(Code.E0403, message=f"Expected a list, JSON string, or pipe-separated string for iterable of variable '{variable}', got {type(iterable).__name__}.")

    def _dry_run_condition(self, args: List[Optional[str]]) -> None:
        """Raise what every run of ``Condition`` with ``args`` fails on; warn of each target a run fails on in its branch.

        An arg is ``None`` when only the run knows it. A run always evaluates the first condition that is not blank, and runs the
        else target when it is the only arg; it runs any other target only when its branch is taken.
        """
        if not args:
            raise OpticsError(Code.E0403, message="No condition-target pairs provided.")
        pairs, else_target = self._split_condition_args(tuple(args))  # type: ignore[arg-type]
        if not pairs:
            if else_target is not None:
                self._get_validated_module_def(else_target)
            return
        first = _every_run_condition(pairs)
        if first is not None:
            self._check_condition_syntax(first)
        for target in [target for _, target in pairs] + [else_target]:
            if target is not None:
                self._warn_of_a_missing_target(target)

    def _check_condition_syntax(self, cond: str) -> None:
        """Raise what a run raises for ``cond`` before it reads a value: a condition that names no module and does not parse."""
        if self._is_module_condition(cond):
            return
        invert = cond.startswith("!")
        actual = cond[1:].strip() if invert else cond
        try:
            expression.check_syntax(_aliased_condition(actual)[0])
        except OpticsError as e:
            # A run takes a negated condition it cannot evaluate as true (#1290); it refuses a part only once every name resolves.
            if invert and (e.code is not Code.E0406 or self._lacks_a_name(actual)):
                return
            if e.code is Code.E0406:
                raise
            raise _cannot_evaluate(cond, e) from e

    def _lacks_a_name(self, cond: str) -> bool:
        """Whether a ``${name}`` in ``cond`` has no value yet, so a run cannot resolve the condition."""
        elements = getattr(self.session, "elements", None)
        values = elements if isinstance(elements, ElementData) else ElementData()
        return any(not values.get_element(ref.name.strip()) for ref in utils.var_refs(cond) if not ref.escaped)

    def _warn_of_a_missing_target(self, target: str) -> None:
        """Warn of why a run fails when it takes the branch of ``target``, unless ``target`` names a module."""
        try:
            self._get_validated_module_def(target)
        except OpticsError as e:
            dry_run_warning(f"{plain(e)} A run that takes this branch fails with {e.code.value}.")

    @checked_args_in_dry_run(_dry_run_condition)
    @resolves_names(_first_condition, _unknown_in_first_condition)
    @substitutes_own_vars
    def condition(self, *args: str) -> Optional[List[Any]]:
        """Evaluates conditions and executes corresponding targets.

        :param args: Condition-target pairs, optionally ending with an else target:
            ``"cond1", "target1", "cond2", "target2", [else_target]``. A condition is a
            module name (prefix ``!`` to invert) or an expression.
        :return: Result of the matched target module, or None if nothing matched.
        """
        internal_logger.debug(f"[CONDITION] Called with args={args}")
        self._ensure_session()
        if not args:
            internal_logger.error("[CONDITION] No condition-target pairs provided.")
            raise OpticsError(Code.E0403, message="No condition-target pairs provided.")
        pairs, else_target = self._split_condition_args(args)
        internal_logger.debug(f"[CONDITION] Parsed pairs={pairs}, else_target={else_target}")
        execution_logger.debug(f"[CONDITION] Evaluating conditions: {pairs}, else_target={else_target}")
        return self._evaluate_conditions(pairs, else_target)

    def _split_condition_args(
        self, args: Tuple[str, ...]
    ) -> Tuple[List[Tuple[str, str]], Optional[str]]:
        """Splits args into condition-target pairs and an optional else target."""
        pairs = [(args[i], args[i + 1]) for i in range(0, len(args) - 1, 2)]
        else_target = args[-1] if len(args) % 2 == 1 else None
        return pairs, else_target

    def _evaluate_conditions(
        self, pairs: List[Tuple[str, str]], else_target: Optional[str]
    ) -> Optional[List[Any]]:
        """
        Evaluates conditions and executes corresponding targets.
        For module-based conditions, returns the result of executing the module if non-empty.
        For expression-based conditions, executes the target if condition is true.
        If none are true, executes else_target if provided.
        """
        internal_logger.debug(f"[_EVALUATE_CONDITIONS] pairs={pairs}, else_target={else_target}")
        for idx, (cond, target) in enumerate(pairs):
            cond_str = cond.strip()
            execution_logger.info(f"Evaluating condition: '{cond_str}'")
            if not cond_str:
                continue
            if self._is_module_condition(cond_str):
                result = self._handle_module_condition(cond_str, target)
                if result is not None:
                    return result
            else:
                result = self._handle_expression_condition(cond_str, target)
                if result is not None:
                    return result
        if else_target is not None:
            internal_logger.debug(f"[_EVALUATE_CONDITIONS] No condition met. Executing ELSE block module '{else_target}'.")
            return self.execute_module(else_target)
        internal_logger.debug("[_EVALUATE_CONDITIONS] No condition met and no ELSE target provided.")
        return None

    def _is_module_condition(self, cond_str: str) -> Optional[bool]:
        """Checks if the condition string is a module name."""
        if not self.modules:
            return False
        # Strip "!" prefix if present before checking
        actual_cond = cond_str[1:].strip() if cond_str.startswith("!") else cond_str
        return self.modules.get_module_definition(actual_cond) is not None

    def _handle_module_condition(self, cond_str: str, target: str) -> Optional[List[Any]]:
        """Runs ``target`` when the condition module passes, or fails with a ``!`` prefix."""
        invert = cond_str.startswith("!")
        actual_cond = cond_str[1:].strip() if invert else cond_str
        if self._module_passes(actual_cond) == invert:
            internal_logger.debug(f"[_EVALUATE_CONDITIONS] Condition '{cond_str}' is not met. Skipping target '{target}'.")
            return None
        try:
            return self.execute_module(target)
        except StepFailed:
            raise
        except Exception as e:
            execution_logger.warning(f"[_EVALUATE_CONDITIONS] Target module '{target}' raised error: {e}.")
            raise StepFailed((target,), e) from e

    def _module_passes(self, module: str) -> bool:
        try:
            self.execute_module(module)
        except Exception as e:
            internal_logger.warning(f"[_EVALUATE_CONDITIONS] Module '{module}' raised error: {e}.")
            return False
        return True

    def _handle_expression_condition(self, cond_str: str, target: str) -> Optional[List[Any]]:
        """Handles evaluation and execution for expression-based conditions."""
        if self._is_condition_true(cond_str):
            internal_logger.debug(f"[_EVALUATE_CONDITIONS] Expression condition '{cond_str}' is True. Executing target '{target}'.")
            return self.execute_module(target)
        internal_logger.debug(f"[_EVALUATE_CONDITIONS] Expression condition '{cond_str}' is False.")
        return None

    def _is_condition_true(self, cond: str) -> bool:
        """A module name is true when the module runs and returns something; anything else is an expression. ``!`` inverts."""
        invert = cond.startswith("!")
        actual_cond = cond[1:].strip() if invert else cond
        if self.modules and hasattr(self.modules, "modules") and actual_cond in self.modules.modules:
            return self._module_succeeds(actual_cond) != invert
        try:
            resolved_cond, values = self._resolve_condition(actual_cond)
            internal_logger.debug(f"[_is_condition_true] Evaluating {resolved_cond} with {values}")
            return bool(self._safe_eval(resolved_cond, values)) != invert
        except Exception as e:
            if isinstance(e, OpticsError) and e.code is Code.E0406:
                raise
            if invert:
                internal_logger.debug(f"[_is_condition_true] Condition '{actual_cond}' failed, but inverting result to True.")
                return True
            raise _cannot_evaluate(cond, e) from e

    def _module_succeeds(self, module: str) -> bool:
        try:
            return bool(self.execute_module(module))
        except Exception as e:
            internal_logger.warning(f"[_is_condition_true] Module '{module}' raised error: {e}. Treating as false condition.")
            return False

    def _resolve_condition(self, cond: str) -> tuple[str, dict[str, Any]]:
        """The condition with each ``${var}`` as a name, and those names' values, which compare with numbers as numbers."""
        runner_elements = getattr(self.session, "elements", None)
        if not isinstance(runner_elements, ElementData):
            raise OpticsError(Code.E0501, message=NO_SESSION_ELEMENT_PRESENT)
        resolved, variables = _aliased_condition(cond)
        values: dict[str, Any] = {}
        for alias, ref in variables.items():
            value = runner_elements.get_first(ref.name.strip())
            if value is None:
                raise _unknown_in_condition(ref)
            values[alias] = _Stored(value)
        if values.keys() - _names_in(resolved):
            raise OpticsError(Code.E0403, message=f"Condition '{cond}' has a ${{variable}} inside quotes. Write it without the quotes.")
        return resolved, values

    @defines_variables(_first_param_variable)
    @resolves_names(_query, _unknown_in_query)
    @substitutes_own_vars
    @raw_params(0)
    @renamed_params(file_path="source")
    def read_data(
        self, input_element: str, source: str | List[Any], query: str = ""
    ) -> List[Any]:
        """
        Reads tabular data from a CSV file, JSON file, environment variable, or a 2D list,
        applies optional filtering and column selection, and stores the result in the session's elements.

        :param input_element: Variable name where the result is stored (e.g. ``${data}``). Prefer ``${name}`` form.
        :param source: Data source. One of: (1) path to a ``.csv`` or ``.json`` file; (2) string
            ``ENV:VAR_NAME`` to use an environment variable (value parsed as JSON, CSV, or plain string);
            (3) a 2D list with first row as headers (Python API only).
        :param query: Optional semicolon-separated parts: ``select=col1,col2`` and/or filter expressions
            (pandas-style), or ``"raw"`` with an ``ENV:`` source to keep the environment value verbatim without
            JSON/CSV parsing. A row must pass every filter, and a ``;`` inside a quoted value is part of it:
            ``region == 'east' or region == 'west';site == 'North; HQ';select=account`` keeps the accounts
            in either region whose site is ``North; HQ``. Any ``${varname}`` in the query is resolved from
            `session.elements` before evaluation. Default ``""``.
        :returns: One matching row: its cells, stored as one text joined with commas. Any other number
            of rows: the values of a single column, or the rows as lists of cells, stored as a JSON list
            that ``Run Loop`` iterates. Also writes into `session.elements` under the name derived from
            `input_element`.
        """
        internal_logger.debug(f"[READ_DATA] Called with input_element={input_element}, source={source}, query={query}")
        self._ensure_session()
        elem_name = _unwrap_var_name(input_element, "READ DATA", "element")
        internal_logger.debug(f"[READ_DATA] Extracted element name: {elem_name}")

        df, direct_env_value = self._load_data_frame(source, raw_env=query.strip().lower() == "raw")
        if direct_env_value is not None:
            # Always store the value in session.elements, even if not in ${name} format
            runner_elements = getattr(self.session, "elements", None)
            if isinstance(runner_elements, ElementData):
                register_secret(runner_elements.secrets, elem_name, direct_env_value)
                runner_elements.remove_element(elem_name)
                runner_elements.add_element(elem_name, direct_env_value)
            else:
                internal_logger.warning("[READ_DATA] Cannot store value: session.elements is not an ElementData instance.")
            return [direct_env_value]

        df = self._ensure_df_string(df)
        select_cols, filters = self._parse_query_string(query)
        df = self._apply_filter(df, filters, query)
        df = self._apply_column_selection(df, select_cols)
        return self._store_result(elem_name, *self._format_result(df))

    def _load_data_frame(self, file_path, *, raw_env: bool = False):
        """Loads data into a DataFrame from list, file, or environment variable."""
        if isinstance(file_path, list):
            data = file_path
            internal_logger.debug(f"[READ_DATA] Loading data from list, first row as headers: {data[0] if data and isinstance(data[0], list) else data}")
            if not data or not isinstance(data, list) or not data[0]:
                return pd.DataFrame(), None
            return pd.DataFrame(data[1:], columns=data[0]), None
        refuse_server_read(self.config_handler.config, "Read Data from a file or ENV: source")
        if reads_environment(file_path):
            return self._load_env_data(file_path.removeprefix(ENV_SOURCE_PREFIX), raw=raw_env)
        elif isinstance(file_path, str):
            return self._load_file_data(file_path), None
        else:
            internal_logger.error("[READ_DATA] file_path must be a list or a file path string.")
            raise OpticsError(Code.E0501, message="file_path must be a list or a file path string.")

    def _load_env_data(self, env_var, *, raw: bool = False):
        env_data = os.environ.get(env_var)
        internal_logger.debug(f"[READ_DATA] Loading data from environment variable: {env_var}")
        if env_data is None:
            raise OpticsError(Code.E0501, message=f"Environment variable '{env_var}' not found.")
        if raw:
            return pd.DataFrame(), env_data

        # Only try JSON parsing if the value looks like JSON (starts with [, {, or ")
        # This prevents numeric strings like "76e75538" from being parsed as scientific notation
        env_data_stripped = env_data.strip()
        looks_like_json = env_data_stripped.startswith(('{', '[', '"'))

        if looks_like_json:
            try:
                json_data = parse_json(env_data, f"ENV:{env_var}", parse_int=str, parse_float=str)
                internal_logger.debug("[READ_DATA] Parsed environment variable as JSON.")
                # If the parsed JSON is a scalar (not list/dict), return as string
                if not isinstance(json_data, (list, dict)):
                    return pd.DataFrame(), str(json_data)
                normalized_data = self._normalize_json_data(json_data)
                return pd.json_normalize(normalized_data), None
            except json.JSONDecodeError:
                # Fall through to CSV parsing
                pass
            except OpticsError:
                raise
            except Exception as e:
                internal_logger.error(f"[READ_DATA] Unexpected error occurred: {e}")
                raise OpticsError(Code.E0501, message=f"Unexpected error while loading environment variable '{env_var}': {e}", cause=e)

        # Try CSV parsing
        internal_logger.debug("[READ_DATA] Failed to parse environment variable as JSON, trying CSV.")
        try:
            df = pd.read_csv(StringIO(env_data), dtype=str, keep_default_na=False)
            internal_logger.debug("[READ_DATA] Parsed environment variable as CSV.")
            if df.empty:
                return pd.DataFrame(), str(env_data)
            return df, None
        except ValueError:
            internal_logger.debug("[READ_DATA] Failed to parse environment variable as CSV, treating as direct value.")
            return pd.DataFrame(), str(env_data)

    def _normalize_json_data(self, json_data):
        """Normalizes JSON data to ensure it's in list format for DataFrame creation."""
        if not isinstance(json_data, dict):
            return json_data

        # Look for the first list value in the dictionary
        for v in json_data.values():
            if isinstance(v, list):
                return v

        # If no list found, convert dict to single-item list
        return [json_data]

    def _load_file_data(self, file_path):
        file_path = self._resolve_file_path(file_path)
        ext = self._get_file_extension(file_path)
        self._check_file_exists(file_path, ext)
        if ext == '.csv':
            return self._load_csv_file(file_path)
        elif ext == '.json':
            return self._load_json_file(file_path)
        else:
            internal_logger.error(f"[READ_DATA] Unsupported file extension: {ext}")
            raise OpticsError(Code.E0501, message=f"Unsupported file extension: {ext}")

    def _resolve_file_path(self, file_path):
        if not os.path.isabs(file_path):
            config_handler = self.config_handler
            project_path = getattr(config_handler.config, 'project_path', None)
            internal_logger.debug(f"[READ_DATA] Resolving relative file path. Project path: {project_path}")
            if project_path:
                file_path = os.path.join(project_path, file_path)
                internal_logger.debug(f"[READ_DATA] Resolved file path: {file_path}")
        return file_path

    def _get_file_extension(self, file_path):
        ext = os.path.splitext(file_path)[-1].lower()
        internal_logger.debug(f"[READ_DATA] File extension: {ext}")
        return ext

    def _check_file_exists(self, file_path, ext):
        if ext in ['.csv', '.json'] and not os.path.exists(file_path):
            internal_logger.error(f"[READ_DATA] File not found: {file_path}")
            raise OpticsError(Code.E0501, message=f"File '{file_path}' with extension '{ext}' does not exist.")

    def _load_csv_file(self, file_path):
        return pd.read_csv(file_path, dtype=str, keep_default_na=False)

    def _load_json_file(self, file_path):
        with open(file_path, 'r', encoding='utf-8') as f:
            json_data = parse_json(f.read(), file_path, parse_int=str, parse_float=str)
        internal_logger.debug(f"[READ_DATA] Loaded JSON file: {file_path}")
        return pd.json_normalize(self._normalize_json_data(json_data))

    def _ensure_df_string(self, df):
        if df is not None and not df.empty:
            return df.astype(object).where(df.notna(), "").astype(str)
        return df

    def _parse_query_string(self, query):
        select_cols = None
        filters = []
        if query:
            internal_logger.debug(f"[READ_DATA] Parsing query: {query}")
            for part in expression.query_clauses(query):
                resolved_part = self._resolve_query_vars(part)
                internal_logger.debug(f"[READ_DATA] Resolved query part: {resolved_part}")
                if resolved_part.startswith(expression.SELECT):
                    select_cols = [c.strip() for c in resolved_part[len(expression.SELECT):].split(',') if c.strip()]
                    internal_logger.debug(f"[READ_DATA] Selected columns: {select_cols}")
                else:
                    filters.append(resolved_part)
        return select_cols, filters

    @staticmethod
    def _is_raw_string_prefix(fragment: str, quote_idx: int) -> bool:
        """Return True when the quote at ``quote_idx`` opens a Python raw-string literal (e.g. ``r'...'``)."""
        idx = quote_idx - 1
        prefix_chars = []
        while idx >= 0 and len(prefix_chars) < 2 and fragment[idx].lower() in ("r", "f", "b", "u"):
            prefix_chars.append(fragment[idx].lower())
            idx -= 1
        if "r" not in prefix_chars:
            return False
        return idx < 0 or not (fragment[idx].isalnum() or fragment[idx] == "_")

    @staticmethod
    def _quote_token_at(fragment: str, index: int, quote: Optional[str]) -> Optional[str]:
        """Return the quote delimiter opened or closed at ``index``, or ``None``."""
        if quote is not None:
            return quote if fragment.startswith(quote, index) else None
        triple = fragment[index:index + 3]
        if triple in ("'''", '"""'):
            return triple
        ch = fragment[index]
        return ch if ch in ("'", '"', "`") else None

    @classmethod
    def _advance_quote_state(
        cls,
        fragment: str,
        quote: Optional[str],
        escaped: bool = False,
        raw: bool = False,
    ) -> tuple[Optional[str], bool, bool]:
        """Advance active quote, backslash-escape state, and raw-string flag across literal text."""
        i = 0
        while i < len(fragment):
            if escaped:
                escaped = False
                i += 1
            elif fragment[i] == "\\" and quote not in (None, "`"):
                escaped = True
                i += 1
            elif (delimiter := cls._quote_token_at(fragment, i, quote)) is not None:
                is_raw = delimiter != "`" and cls._is_raw_string_prefix(fragment, i)
                quote, raw = (None, False) if quote == delimiter else (delimiter, is_raw)
                i += len(delimiter)
            else:
                i += 1
        return quote, escaped, raw

    @staticmethod
    def _neutralize_trailing_backslash(literal: str, escaped: bool, raw: bool, should_neutralize: bool) -> str:
        """Escape an odd trailing backslash inside an ordinary quoted string before variable insertion."""
        if escaped and not raw and should_neutralize:
            return f"{literal}\\"
        return literal

    def _substitute_quoted_vars(
        self,
        text: str,
        render_ref: Callable[[utils.VarRef, Optional[str], bool, str], str],
        *,
        track_quotes: bool = True,
        neutralize_unescaped: bool = True,
    ) -> str:
        """Replace ``${var}`` and ``$${var}`` refs while tracking surrounding quote and raw-string state."""
        parts: list[str] = []
        pos = 0
        quote: Optional[str] = None
        escaped = False
        raw = False
        for ref in utils.var_refs(text):
            literal_end = ref.start - 1 if ref.escaped else ref.start
            literal = text[pos:literal_end]
            if track_quotes:
                quote, escaped, raw = self._advance_quote_state(literal, quote, escaped, raw)
                literal = self._neutralize_trailing_backslash(literal, escaped, raw, ref.escaped or neutralize_unescaped)
                escaped = False
            parts.extend((literal, render_ref(ref, quote, raw, text[ref.end:])))
            pos = ref.end
        parts.append(text[pos:])
        return "".join(parts)

    @staticmethod
    def _format_raw_value(text: str, quote: str, tail: str) -> str:
        """Validate and return text inserted into a Python raw string literal without backslash doubling."""
        trailing_bs = len(text) - len(text.rstrip("\\"))
        ends_at_delimiter = tail.startswith(quote)
        invalid_end = (
            (ends_at_delimiter and trailing_bs % 2 == 1)
            or (len(quote) == 3 and ends_at_delimiter and text.endswith(quote[0]))
        )
        if quote in text or invalid_end:
            raise OpticsError(
                Code.E0403,
                message=f"Value '{text}' cannot be represented inside a {quote} raw string literal.",
            )
        return text

    @classmethod
    def _format_query_value(
        cls,
        value: Any,
        quote: Optional[str],
        raw_select: bool,
        raw: bool = False,
        tail: str = "",
    ) -> str:
        """Format a resolved variable value for a ``Read Data`` query clause."""
        if raw_select:
            return str(value)
        if quote == "`":
            text = str(value)
            if "`" in text:
                raise OpticsError(
                    Code.E0403,
                    message=f"Backtick-quoted identifier value '{text}' cannot contain '`'.",
                )
            return text
        if not isinstance(value, str):
            return str(value)
        if quote is not None and raw:
            return cls._format_raw_value(value, quote, tail)
        active_quote = quote[0] if quote is not None else "'"
        escaped = value.replace("\\", "\\\\").replace(active_quote, f"\\{active_quote}")
        return escaped if quote is not None else f"'{escaped}'"

    def _resolve_query_vars(self, q):
        runner_elements = self._get_or_create_session_elements()
        is_select = q.lstrip().startswith(expression.SELECT)

        def render_ref(ref: utils.VarRef, quote: Optional[str], raw: bool, tail: str) -> str:
            if ref.escaped:
                written = f"${{{ref.name}}}"
                return written if is_select or quote is None else self._format_query_value(written, quote, is_select, raw, tail)
            var_name = ref.name.strip()
            value = runner_elements.get_first(var_name)
            internal_logger.debug(f"[READ_DATA] Resolving variable in query: {var_name} -> {value}")
            if value is None:
                raise _unknown_in_query(ref, q)
            return self._format_query_value(value, quote, is_select, raw, tail)

        return self._substitute_quoted_vars(q, render_ref, track_quotes=not is_select)

    def _apply_filter(self, df, filters, query):
        if filters:
            df = expression.filter_rows(df, filters)
            internal_logger.debug(f"[READ_DATA] Applied filters: {filters}")
        if df is not None and df.empty and query:
            internal_logger.error(f"[READ_DATA] No data found matching the query/filter: '{query}'")
            raise OpticsError(Code.E0403, message=f"No data found matching the query/filter: '{query}'")
        return df

    def _apply_column_selection(self, df, select_cols):
        if select_cols:
            missing = [c for c in select_cols if c not in df.columns]
            if missing:
                internal_logger.error(f"[READ_DATA] Columns not found in data: {missing}")
                raise OpticsError(Code.E0403, message=f"Columns not found in data: {missing}")
            df = df.loc[:, select_cols]
            internal_logger.debug(f"[READ_DATA] Selected columns from DataFrame: {select_cols}")
        return df

    def _format_result(self, df) -> tuple[str, List[Any], List[str]]:
        """The text to store, the value to return and the cells to mask on their own under a secret name.

        One row is stored as its cells joined by commas. Any other number of rows is stored as a JSON
        list, which Run Loop iterates: of the values when there is one column, else of the rows. Run Loop
        hands each value on alone, so each cell is masked as well as the whole text.
        """
        rows = [[str(cell) for cell in row] for row in df.values.tolist()]
        internal_logger.debug(f"[READ_DATA] Resulting data: {len(rows)} row(s).")
        if len(rows) == 1:
            return ",".join(rows[0]), rows[0], []
        values = [row[0] for row in rows] if len(df.columns) == 1 else rows
        return json.dumps(values, ensure_ascii=False), values, [cell for row in rows for cell in row]

    def _store_result(self, elem_name, store_value, result, cells):
        runner_elements = self.session.elements
        if isinstance(runner_elements, ElementData):
            for text in (store_value, *cells):
                register_secret(runner_elements.secrets, elem_name, text)
            internal_logger.debug(f"[READ_DATA] Storing value under element '{elem_name}': {store_value}")
            runner_elements.remove_element(elem_name)
            runner_elements.add_element(elem_name, store_value)
        else:
            internal_logger.warning("[READ_DATA] Cannot store value: session.elements is not an ElementData instance.")
        return result

    def _require_pool_meeting(self, keyword_name: str):
        meet = self.session.group.meeting if self.session is not None else None
        if meet is None and self.session is not None and len(self.session.group.devices) > 1:
            raise OpticsError(
                Code.E0501,
                message=f"{keyword_name} runs only in `optics execute --on` when a setup has several devices.",
            )
        return meet

    def wait_for_devices(self, point: str, timeout: str = "60") -> None:
        """Waits until every device of a pool run reaches ``point``, then all of them go on at the same moment.

        Outside a pool run with one device, it goes on at once.

        :param point: The name of the meeting point. Every device waits at the same name.
        :param timeout: Seconds to wait for the other devices.
        """
        meet = self._require_pool_meeting("Wait For Devices")
        if meet is not None:
            meet(point, None, float(timeout))

    @raw_params(1)
    def check_across_devices(self, value: str, rule: str, timeout: str = "60") -> str:
        """Checks ``value`` from every device of a pool run against one rule, once every device has given it.

        ``rule`` counts the devices whose value is a text, ``Booked: exactly 1`` for a seat that only one device
        may get, with ``at most`` and ``at least`` too; ``same`` wants every device's value to be the same. A
        ``${name}`` in ``rule`` takes each device's own value, so ``${ticket}: exactly 1`` wants every device's
        ticket to differ. Outside a pool run with one device, that device's value is checked.

        :param value: This device's value, such as what the screen said after a step.
        :param rule: ``<value>: exactly <n>``, ``<value>: at most <n>``, ``<value>: at least <n>`` or ``same``.
        :param timeout: Seconds to wait for the other devices.
        :return: Each value with the devices that had it.
        """
        meet = self._require_pool_meeting("Check Across Devices")
        own_rule = self._resolve_placeholders(rule)
        # The devices meet at the rule as written: with each device's ${name} filled in, they would never meet.
        values = meet(f"check: {rule}", value, float(timeout)) if meet is not None else {"this device": value}
        kept, said = judge(own_rule, values)
        if not kept:
            raise OpticsError(Code.E0401, message=f"'{own_rule}' does not hold: {said}.")
        return said

    @defines_variables(_first_param_variable)
    @resolves_names(_expression, _unknown_in_expression)
    @substitutes_own_vars
    @raw_params(0)
    def evaluate(self, param1: str, param2: str) -> Any:
        """Evaluates an expression and stores the result in session.elements.

        :param param1: Variable name to store the result under, e.g. ``${result}``.
        :param param2: Expression to evaluate; ``${var}`` refs are substituted first,
            then run through a restricted eval (arithmetic, comparisons, ternary).
        :return: The evaluated result (also stored as a string in session.elements).
        """
        self._ensure_session()
        var_name = _unwrap_var_name(param1, "EVALUATE", "param1")
        runner_elements = self._get_or_create_session_elements()
        result = self._compute_expression(param2)
        runner_elements.remove_element(var_name)
        runner_elements.add_element(var_name, str(result))
        return result

    def _compute_expression(self, param2: str) -> Any:
        """Computes an expression by resolving variables and evaluating it."""
        runner_elements = getattr(self.session, "elements", None)
        if not isinstance(runner_elements, ElementData):
            raise OpticsError(Code.E0702, message=NO_SESSION_ELEMENT_PRESENT)

        def render_ref(ref: utils.VarRef, quote: Optional[str], raw: bool, tail: str) -> str:
            if ref.escaped:
                written = f"${{{ref.name}}}"
                return self._format_query_value(written, quote, raw_select=False, raw=raw, tail=tail) if quote is not None else written
            value = runner_elements.get_first(ref.name)
            if value is None:
                raise _unknown_in_expression(ref, param2)
            return str(value)

        return self._safe_eval(
            self._substitute_quoted_vars(param2, render_ref, neutralize_unescaped=False)
        )

    def _safe_eval(self, text: str, values: dict[str, Any] | None = None) -> Any:
        """Evaluate ``text`` with session variables and ``values`` as names, through the restricted evaluator."""
        runner_elements = getattr(self.session, "elements", None)
        if not isinstance(runner_elements, ElementData):
            raise OpticsError(Code.E0702, message=NO_SESSION_ELEMENT_PRESENT)
        return expression.evaluate(text, {**{k: v[0] for k, v in runner_elements.elements.items() if v}, **(values or {})})

    def _detect_date_format(self, date_str: str) -> str:
        """Detect the format of the input date string."""
        common_formats = [
            "%m/%d/%Y",  # 04/25/2025
            "%d/%m/%Y",  # 25/04/2025
            "%Y-%m-%d",  # 2025-04-25
            "%d-%m-%Y",  # 25-04-2025
            "%Y/%m/%d",  # 2025/04/25
        ]
        for fmt in common_formats:
            try:
                datetime.strptime(date_str, fmt)
                return fmt
            except ValueError:
                continue
        raise OpticsError(Code.E0403, message=f"Unable to detect date format for input: {date_str}")

    @defines_variables(_first_param_variable)
    @raw_params(0)
    def date_evaluate(
        self, param1: str, param2: str, param3: str, param4: Optional[str] = "%d %B"
    ) -> str:
        """
        Evaluates a date expression based on an input date and stores the result in session.elements.

        :param param1: The variable name (placeholder) where the evaluated date result will be stored.
        :param param2: The input date string (e.g., ``"04/25/2025"`` or ``"2025-04-25"``). Format is auto-detected.
        :param param3: The date expression to evaluate, such as ``"+1 day"``, ``"-2 days"``, or ``"today"``.
        :param param4: The output format for the evaluated date (default is ``"%d %B"``, e.g., ``"26 April"``).
        :returns: The resulting evaluated and formatted date string.
        :raises OpticsError: If the session is not present, the input date format cannot be detected,
            or the expression format is invalid.

        Example:

            date_evaluate("tomorrow", "04/25/2025", "+1 day")
            -> Stores "26 April" in session.elements["tomorrow"]
        """
        self._ensure_session()

        var_name = _unwrap_var_name(param1, "EVALUATE", "param1")
        input_date = param2.strip()
        expression = param3.strip()
        output_format = param4 or "%d %B"

        # Detect input format
        input_format = self._detect_date_format(input_date)

        # Parse current date
        base_date = datetime.strptime(input_date, input_format)

        # Parse and apply expression
        expr = expression.lower()
        if expr.startswith(("+", "-")):
            number, unit = expr[1:].split()
            days = int(number)
            if not unit.startswith("day"):
                raise OpticsError(Code.E0403, message=f"Unsupported unit in expression: {unit}")
            base_date += timedelta(days=days if expr[0] == "+" else -days)
        elif expr not in ("today", "now"):
            raise OpticsError(Code.E0403, message=f"Unsupported expression format: {expression}")

        # Format result
        result = base_date.strftime(output_format)

        # Store in session.elements
        self._get_or_create_session_elements().store(var_name, result)
        return result

    def _api_named(self, identifier: str) -> tuple[ApiCollection, ApiDefinition]:
        """The collection and the definition ``collection.api_name`` names."""
        collection_name, api_name = self._parse_api_identifier(identifier)
        collection = self._get_api_collection(collection_name)
        return collection, self._get_api_definition(collection, api_name, collection_name)

    def _api_extracts(self, identifier: str | None, deferred: frozenset[str]) -> list[str]:
        """What an ``Invoke API`` step defines: the extracts of the API it names, or of every API when only the run knows which.

        For a named API, a dry run also reads each ``${name}`` its request sends, as the run does before it sends it.
        """
        if identifier is not None:
            collection, api_def = self._api_named(identifier)
            self._check_request_names(collection, api_def, deferred)
            self._warn_max_ms_not_below_timeout(identifier, api_def)
            return api_def.extract_names
        apis = getattr(self.session, "apis", None)
        collections = apis.collections.values() if isinstance(apis, ApiData) else ()
        return [name for collection in collections for api in collection.apis.values() for name in api.extract_names]

    def _check_request_names(self, collection: ApiCollection, api_def: ApiDefinition, deferred: frozenset[str]) -> None:
        """Fail as the run does on a ``${name}`` the request sends that has no value, unless another step may define it first.

        The run resolves the endpoint, then the collection's and the API's headers, then the body (``_prepare_request_details``).
        """
        if self.session is None or not isinstance(self.session.elements, ElementData):
            return
        elements = self.session.elements
        headers = {**collection.global_headers, **api_def.request.headers}
        for ref in _request_refs([api_def.endpoint, headers, api_def.request.body]):
            name = ref.name.strip()
            if ref.escaped or (elements.get_element(name) is None and name in deferred):
                continue
            self._resolve_param(f"${{{ref.name}}}")

    def _warn_max_ms_not_below_timeout(self, identifier: str, api_def: ApiDefinition) -> None:
        """Warn once per API when its ``max_ms`` is not below its request timeout.

        The timeout limits each wait for the server, not the whole response, so a response that stalls that long
        fails with E0401 before ``max_ms`` is checked; one that keeps sending past it can still fail on ``max_ms``.
        """
        max_ms = api_def.expected_result.max_ms if api_def.expected_result is not None else None
        timeout = api_def.request.timeout or DEFAULT_API_TIMEOUT_S
        if max_ms is None or max_ms < timeout * 1000 or identifier in self._max_ms_warned:
            return
        self._max_ms_warned.add(identifier)
        source = "request.timeout" if api_def.request.timeout else "default request timeout"
        dry_run_warning(
            f"API '{identifier}': expected_result.max_ms of {max_ms} ms is not below its {source} of {timeout} s,"
            " so a response that stalls that long fails with E0401 before max_ms is checked."
        )

    @checked_in_dry_run("api_identifier", _api_extracts)
    def invoke_api(self, api_identifier: str) -> dict[str, Any]:
        """Invokes an API call based on a definition from the session's API data.

        :param api_identifier: API to call, in ``collection.api_name`` form.
        :return: ``status_code``, ``headers``, ``body`` and ``elapsed_ms`` of the response; ``elapsed_ms`` runs
            until the response headers arrive and counts every redirect hop, as ``expected_result.max_ms`` does.
        """
        internal_logger.debug(f"[INVOKE_API] Called with api_identifier={api_identifier}")
        self._ensure_session()
        collection, api_def = self._api_named(api_identifier)
        literals = _escaped_literals([api_def.endpoint, collection.global_headers, api_def.request.headers, api_def.request.body])

        try:
            url, headers, payload = self._prepare_request_details(collection, api_def, literals)
        finally:
            self._forget_extracts(api_def)
        response, elapsed_ms = self._execute_request(url, headers, payload, api_def.request.method, api_def.request.timeout, literals)
        internal_logger.debug(f"[INVOKE_API] Received response: status_code={response.status_code}")
        try:
            self._process_response(response, api_def, elapsed_ms)
        except Exception:
            self._forget_extracts(api_def)
            raise
        internal_logger.debug(f"[INVOKE_API] Finished processing response for API: {api_identifier}")
        return {
            "status_code": response.status_code,
            "headers": dict(response.headers),
            "body": self._response_body(response),
            "elapsed_ms": elapsed_ms,
        }

    def _forget_extracts(self, api_def) -> None:
        """Drop what this call extracts, so a later step fails on the missing variable instead of sending an earlier one."""
        if api_def.expected_result and api_def.expected_result.extract:
            elements = self._get_or_create_session_elements()
            for name in api_def.expected_result.extract:
                elements.remove_element(name)

    def _response_body(self, response: requests.Response) -> Any:
        """Parsed JSON body, or the raw text when the response is not JSON."""
        try:
            return response.json()
        except ValueError:
            return response.text

    def _parse_api_identifier(self, identifier: str) -> Tuple[str, str]:
        """Parses 'collection.api' into a tuple."""
        parts = identifier.split(".", 1)
        if len(parts) != 2:
            raise OpticsError(Code.E0403, message=f"Invalid API identifier format: '{identifier}'. Expected 'collection.api_name'.")
        return parts[0], parts[1]

    def _get_api_collection(self, name: str) -> ApiCollection:
        """Retrieves an API collection from the session."""
        if self.session is None:
            raise OpticsError(Code.E0702, message=NO_SESSION_PRESENT)
        if not isinstance(self.session.apis, ApiData):
            raise OpticsError(Code.E0702, message="session instance does not have a valid 'apis' attribute.")
        collection = self.session.apis.collections.get(name)
        if not collection:
            collections = self.session.apis.collections
            more = utils.did_you_mean(name, list(collections)) if collections else " The project defines no API collections."
            raise OpticsError(Code.E0601, message=f"API collection '{name}' not found.{more}")
        return collection

    def _get_api_definition(self, collection: ApiCollection, name: str, collection_key: str) -> ApiDefinition:
        """Retrieves a specific API definition from a collection."""
        api_def = collection.apis.get(name)
        if not api_def:
            raise OpticsError(Code.E0601, message=f"API '{name}' not found in collection '{collection_key}'.{utils.did_you_mean(name, list(collection.apis))}")
        return api_def

    def _prepare_request_details(self, collection, api_def, literals: set[str]) -> tuple[str, dict[str, str], bytes | None]:
        """Constructs the full request URL, the headers and the body's bytes as sent."""
        endpoint = self._resolve_placeholders(api_def.endpoint)
        full_url = _join_api_url(collection.base_url, endpoint)

        headers = self._resolve_placeholders(_merge_headers(collection.global_headers, api_def.request.headers))
        held, payload = self._request_body(api_def.name, api_def.request.body, headers)
        self._learn_secrets(http_secrets.sent_secrets(headers, held), literals)
        # What the body holds rather than its text, so a secret written with an escape such as \/ is masked here too.
        internal_logger.debug(f"[INVOKE_API] Prepared request details: url={full_url}, headers={_redact_headers(headers)}, body={held}, method={api_def.request.method}")
        return full_url, headers, payload

    @staticmethod
    def _content_type_name(headers: Mapping[str, str]) -> str | None:
        return next((name for name in headers if name.lower() == "content-type"), None)

    @staticmethod
    def _content_type(headers: Mapping[str, str]) -> str:
        """The Content-Type header's value, whatever the case of its name; empty when it is absent."""
        name = FlowControl._content_type_name(headers)
        return headers[name] if name else ""

    @staticmethod
    def _media_type(headers: Mapping[str, str]) -> str | None:
        """The Content-Type's type/subtype in lower case without its parameters; None when it is absent or blank."""
        return FlowControl._content_type(headers).split(";", 1)[0].strip().lower() or None

    @staticmethod
    def _holds_json(media_type: str) -> bool:
        subtype = media_type.partition("/")[2]
        return subtype.endswith("json") or subtype in JSON_SEQUENCE_SUBTYPES

    @staticmethod
    def _body_charset(headers: Mapping[str, str]) -> str:
        """The charset a body goes in: UTF-8 for JSON, else the one its Content-Type declares (``_declared_charset``)."""
        return "utf-8" if FlowControl._holds_json(FlowControl._media_type(headers) or DEFAULT_MEDIA_TYPE) else _declared_charset(headers)

    def _request_body(self, api_name: str, written: Any, headers: dict[str, str]) -> tuple[Any, bytes | None]:
        """Decides the bytes a request sends and the Content-Type they go under, the one place that does, and
        returns what they hold (their JSON, else their text).

        An omitted body sends no bytes. Bytes sent without a Content-Type, or under a blank one, go as JSON, and the
        Content-Type is written into ``headers``, the caller's dict, to say so. A YAML mapping or list is sent as JSON.
        Text under a JSON Content-Type is filled with each value escaped inside a JSON string and as it is outside one;
        text that is still not JSON goes as one JSON string, unless the type holds a JSON text per line or record. Text
        under any other Content-Type is filled and sent as written.
        """
        if written is None:
            return None, None
        media_type = self._media_type(headers)
        if media_type is None:
            media_type = DEFAULT_MEDIA_TYPE
            headers[self._content_type_name(headers) or "Content-Type"] = media_type
        subtype = media_type.partition("/")[2]
        if not isinstance(written, str):
            try:
                text = json.dumps(self._iso_dates(self._resolve_placeholders(written)), allow_nan=False)
            except (TypeError, ValueError) as e:
                raise OpticsError(Code.E0403, message=f"The body of API '{api_name}' is not JSON", cause=e)
            held = json.loads(text)
        elif self._holds_json(media_type):
            text = self._json_body_text(written)
            held, is_json = self._json_or_text(text)
            if not is_json and subtype not in JSON_SEQUENCE_SUBTYPES:
                held = self._resolve_placeholders(written)
                text = json.dumps(held)
        else:
            text = self._resolve_placeholders(written)
            held, _ = self._json_or_text(text)
        return held, _body_bytes(text, headers)

    @staticmethod
    def _json_or_text(text: str) -> tuple[Any, bool]:
        """What ``text`` holds and whether it is JSON: its JSON when it is, else the text."""
        try:
            return json.loads(text), True
        except ValueError:
            return text, False

    @staticmethod
    def _iso_dates(value: Any) -> Any:
        """YAML reads an unquoted 2026-12-24 as a date, which JSON has no type for, so it is sent as ISO 8601 text."""
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, dict):
            return {FlowControl._iso_dates(key): FlowControl._iso_dates(item) for key, item in value.items()}
        if isinstance(value, list):
            return [FlowControl._iso_dates(item) for item in value]
        return value

    def _json_body_text(self, written: str) -> str:
        """The text with each value escaped as a JSON string's content inside a string literal, and as it is outside one."""
        pos, quoted = 0, False

        def fill(ref: utils.VarRef) -> str:
            nonlocal pos, quoted
            quoted = self._ends_in_json_string(written[pos:ref.start], quoted)
            pos = ref.end
            value = self._placeholder_value(ref)
            return self._json_string_content(value) if quoted else value

        return utils.substitute_vars(written, fill, unescape=True)

    @staticmethod
    def _json_string_content(value: str) -> str:
        """``value`` as the content of a JSON string: escaped, kept as UTF-8, and a lone surrogate (a cut-off emoji from
        an earlier response) as ``\\uXXXX``, since UTF-8 cannot hold it."""
        return _LONE_SURROGATE.sub(lambda m: f"\\u{ord(m.group()):04x}", json.dumps(value, ensure_ascii=False)[1:-1])

    @staticmethod
    def _ends_in_json_string(text: str, quoted: bool) -> bool:
        """Whether JSON text that starts inside a string literal when ``quoted`` ends inside one."""
        escaped = False
        for char in text:
            if escaped:
                escaped = False
            elif quoted and char == "\\":
                escaped = True
            elif char == '"':
                quoted = not quoted
        return quoted

    def _resolve_placeholders(self, data: Any) -> Any:
        """Recursively resolves ${...} placeholders in strings, dicts, or lists; a $${name} is the literal ${name}."""
        if isinstance(data, str):
            return utils.substitute_vars(data, self._placeholder_value, unescape=True)
        if isinstance(data, dict):
            return {k: self._resolve_placeholders(v) for k, v in data.items()}
        if isinstance(data, list):
            return [self._resolve_placeholders(i) for i in data]
        return data

    def _learn_secrets(self, texts: set[str], literals: set[str]) -> None:
        """Mask each text a call teaches, measured as sent, but not one made only of ``${name}``s its file escapes (with
        spaces or quotes around them, or after an auth scheme): masking that would hide every later ``${name}`` in the
        logs. A credential that holds one is masked whole."""
        def kept(text: str) -> bool:
            rest = text
            for literal in literals:
                rest = rest.replace(literal, "")
            left = rest.strip(" \t\r\n\"'")
            return bool(left) and (rest == text or left.lower() not in http_secrets.AUTH_SCHEMES)
        self._remember_secrets({text for text in texts if kept(text)}, http_secrets.LEARNED_SECRET_MIN_LENGTH)

    def _placeholder_value(self, ref: utils.VarRef) -> str:
        """The value of ``${name}``, masked from now on when ``name`` reads as a secret, whatever field it fills."""
        value = self._resolve_param(f"${{{ref.name}}}")
        if is_secret_name(ref.name):
            self._remember_secrets({value}, MIN_SECRET_LENGTH)
        return value

    def _execute_request(
        self, url: str, headers: Mapping[str, str], payload: bytes | None, method: str, timeout: int | None, literals: set[str],
    ) -> tuple[requests.Response, float]:
        """Executes the HTTP request and returns the response with the milliseconds it took (``_answer_ms``); ``literals``
        are the ``${name}`` texts the file escapes, which a response that echoes them does not teach as secrets."""
        if timeout is not None and timeout <= 0:
            raise OpticsError(Code.E0503, message="API request timeout must be greater than zero.")
        try:
            config_handler = self.config_handler
            execution_output_path = config_handler.config.execution_output_path
            api_log_dir = execution_output_path

            api_log_file_path = None
            api_har_file_path = None
            if api_log_dir:
                os.makedirs(api_log_dir, exist_ok=True)
                api_log_file_path = os.path.join(api_log_dir, "api_details.log")
                api_har_file_path = os.path.join(api_log_dir, "api_details.har")

            start_time = datetime.now(timezone.utc)
            response = _send_api_request(
                config_handler.config, method, url, headers, payload, DEFAULT_API_TIMEOUT_S if timeout is None else timeout
            )
            time_taken = _answer_ms(response)
            self._learn_secrets(http_secrets.received_secrets(response, self._response_body(response)), literals)

            if api_log_dir and api_log_file_path is not None:
                body = None if payload is None else payload.decode(self._body_charset(headers))
                self._write_api_log(api_log_file_path, method, url, headers, body, response, time_taken)
                self._write_api_har(
                    api_har_file_path,
                    start_time,
                    time_taken,
                    method,
                    url,
                    headers,
                    body,
                    response,
                )

            return response, time_taken
        except requests.RequestException as e:
            internal_logger.error(f"API request to {url} failed: {e}")
            raise OpticsError(Code.E0401, message=f"API request to {url} failed: {plain(e)}", cause=e)

    def _remember_secrets(self, values: set[str], min_length: int) -> None:
        """Mask each value in later logs."""
        elements = self._get_or_create_session_elements()
        elements.secrets.update(value for value in values if len(value) >= min_length)
        use_secrets(elements.secrets)

    def _write_api_log(self, log_file_path, method, url, headers, body, response, elapsed_ms):
        """Append one JSON object per call, so no URL or response text can forge another record."""
        record = {
            "timestamp": datetime.now().isoformat(),
            "method": method,
            "url": url,
            "headers": _redact_headers(headers),
            "body": body,
            "status_code": response.status_code,
            "elapsed_ms": elapsed_ms,
            "response_body": self._response_body(response),
        }
        with open(log_file_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")

    def _write_api_har(
        self,
        har_file_path,
        start_time,
        time_taken,
        method,
        url,
        headers,
        body,
        response,
    ):
        """Writes API request/response details to a HAR file, with the body as sent."""
        parsed_url = urlparse(url)
        query_string = [{"name": k, "value": v} for k, v in parse_qsl(parsed_url.query)]
        safe_req_headers = _redact_headers(headers)
        safe_resp_headers = _redact_headers(response.headers)

        post_data = None
        if body is not None:
            post_data = {"mimeType": self._content_type(headers), "text": body}

        har_entry = {
            "startedDateTime": start_time.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "time": time_taken,
            "request": {
                "method": method,
                "url": url,
                "httpVersion": "HTTP/1.1",
                "cookies": [],
                "headers": [{"name": k, "value": v} for k, v in safe_req_headers.items()],
                "queryString": query_string,
                "postData": post_data,
                "headersSize": -1,
                "bodySize": 0 if body is None else len(body.encode(self._body_charset(headers))),
            },
            "response": {
                "status": response.status_code,
                "statusText": response.reason,
                "httpVersion": "HTTP/1.1",
                "cookies": [],
                "headers": [
                    {"name": k, "value": v} for k, v in safe_resp_headers.items()
                ],
                "content": {
                    "size": len(response.content),
                    "mimeType": response.headers.get("Content-Type", ""),
                    "text": response.text,
                },
                "redirectURL": response.headers.get("Location", ""),
                "headersSize": -1,
                "bodySize": len(response.content),
            },
            "cache": {},
            "timings": {
                "wait": time_taken,
                "send": -1,
                "receive": -1,
            },
        }

        _append_har_entry(har_file_path, json.dumps(har_entry).encode("utf-8"))

    def _process_response(self, response: requests.Response, api_def: ApiDefinition, elapsed_ms: float) -> None:
        """Checks the response against its definition, then saves what it extracts to session elements."""
        if not api_def.expected_result:
            internal_logger.debug("No expected_result defined in API definition.")
            return

        expected_status = api_def.expected_result.expected_status
        if expected_status is not None and response.status_code != expected_status:
            raise OpticsError(
                Code.E0410,
                message=f"API '{api_def.name}' returned status {response.status_code}, expected {expected_status}.",
            )
        max_ms = api_def.expected_result.max_ms
        if max_ms is not None and elapsed_ms > max_ms:
            raise OpticsError(
                Code.E0410,
                message=f"API '{api_def.name}' answered in {elapsed_ms} ms, over its max_ms of {max_ms} ms.",
            )

        schema = api_def.expected_result.json_schema
        if schema is None and not (api_def.expected_result.extract or api_def.expected_result.jsonpath_assertions):
            return
        response_data = self._parse_response_json(response, api_def.name)
        # Before the schema check, whose reason can quote a value an extract would store under a secret name.
        self._remember_secret_extracts(response_data, api_def.expected_result.extract or {})
        if schema is not None:
            api_schema.check_body(api_def.name, schema, response_data)
        self._log_extraction_attempt(api_def.expected_result.extract)

        if api_def.expected_result.extract:
            self._extract_values_from_response(response_data, api_def.expected_result.extract)

        if api_def.expected_result.jsonpath_assertions:
            self._evaluate_jsonpath_assertions(
                response_data, api_def.expected_result.jsonpath_assertions
            )

    def _parse_response_json(self, response: requests.Response, api_name: str):
        """Parses the JSON response or raises OpticsError if it is invalid."""
        try:
            return response.json()
        except json.JSONDecodeError as e:
            raise OpticsError(Code.E0410, message=f"API '{api_name}' response is not valid JSON: {plain(e)}", cause=e)

    def _log_extraction_attempt(self, extract_paths):
        """Logs the extraction attempt based on available paths."""
        if not extract_paths:
            internal_logger.debug("No extraction paths defined in API definition.")
        else:
            internal_logger.debug(
                f"Attempting to extract values using paths: {extract_paths}"
            )

    def _remember_secret_extracts(self, response_data, extract_paths) -> None:
        """Mask what each extract reads into a secret name; an earlier extract's log may hold a later one's value."""
        for name, path in extract_paths.items():
            if is_secret_name(name):
                self._remember_secrets(http_secrets.named_texts(_extract_matches_quietly(response_data, path)), MIN_SECRET_LENGTH)

    def _extract_values_from_response(self, response_data, extract_paths):
        """Extracts values from response data using specified paths."""
        for element_name, path in extract_paths.items():
            self._extract_and_store_single_value(response_data, element_name, path)

    def _extract_and_store_single_value(self, response_data, element_name: str, path: str):
        """Extracts a single value and stores it in session elements."""
        value = self._extract_from_json(response_data, element_name, path)
        runner_elements = self._get_or_create_session_elements()
        runner_elements.remove_element(element_name)
        runner_elements.add_element(element_name, value)
        internal_logger.debug(f"Extracted '{element_name}' = '{value}' from response.")

    def _get_or_create_session_elements(self) -> ElementData:
        """Gets session elements or creates if not properly initialized.

        `optics serve` creates every session with `elements=None` and offers no way to fill
        it, so raising here left `Invoke API` unusable there — its `extract` had nowhere to
        put a value. `TestRunner` already substitutes an empty `ElementData` in the same
        case, so creating one is the reading the runner has always taken.
        """
        runner_elements = getattr(self.session, "elements", None)
        if not isinstance(runner_elements, ElementData):
            runner_elements = ElementData()
            self.session.elements = runner_elements
        return runner_elements

    def _evaluate_jsonpath_assertions(
    self, data: Any, assertions: list[dict[str, Any]]
    ) -> None:
        """Evaluates JSONPath assertions against the response data."""
        for assertion in assertions:
            path = assertion.get("path")
            condition = assertion.get("condition")
            if not path or not condition:
                internal_logger.warning(
                    f"Skipping malformed JSONPath assertion: {assertion}"
                )
                continue

            try:
                found, matched_value = expression.jsonpath_first(data, path)

                if not found:
                    internal_logger.warning(f"[JSONPATH] JSONPath '{path}' found no match.")
                    raise OpticsError(Code.E0410, message=f"JSONPath '{path}' found no match.")

                if not expression.check_condition(condition, matched_value):
                    internal_logger.warning(f"[JSONPATH] JSONPath assertion failed: Path '{path}', Condition '{condition}', Matched value '{matched_value}'.")
                    raise OpticsError(
                        Code.E0410,
                        message=f"JSONPath assertion failed: Path '{path}', Condition '{condition}', Matched value '{matched_value}'.",
                    )
                internal_logger.debug(
                    f"JSONPath assertion passed: Path '{path}', Condition '{condition}'."
                )
            except OpticsError:
                raise
            except Exception as e:
                raise OpticsError(
                    Code.E0503, message=f"Error evaluating JSONPath assertion {assertion}", cause=e,
                ) from e

    def _extract_from_json(self, data: Any, element_name: str, path: str) -> Any:
        """Extracts a value using a JSONPath expression, or the bare ``a.b`` form."""
        try:
            matches = _extract_matches(data, path)
        except Exception as e:  # noqa: BLE001 - a bad path is a definition error and not a crash
            raise OpticsError(Code.E0503, message=f"Extract '{element_name}': '{path}' is not a valid JSONPath", cause=e) from e
        if not matches:
            raise OpticsError(Code.E0410, message=f"Extract '{element_name}': '{path}' matched nothing in the response.")
        if matches[0] is None:
            raise OpticsError(Code.E0410, message=f"Extract '{element_name}': '{path}' is null in the response.")
        return matches[0]


def _extract_matches(data: Any, path: str) -> list[Any]:
    """What an extract's ``path`` matches: JSONPath, or the bare ``a.b`` form."""
    return expression.jsonpath_matches(data, path if path.lstrip().startswith("$") else f"$.{path}")


def _extract_matches_quietly(data: Any, path: str) -> list[Any]:
    """What ``_extract_matches`` reads, or nothing when the path does not parse; the extract itself reports that."""
    try:
        return _extract_matches(data, path)
    except Exception:
        return []


def _escaped_literals(written: Any) -> set[str]:
    """Each ``${name}`` an API file's value escapes as ``$${name}``, at any depth: text it sends as it is, never a
    credential. One that JSON text writes with an escape (``$${a\\/b}``) is also taken as the body holds it."""
    if isinstance(written, str):
        literals = {written[ref.start:ref.end] for ref in utils.var_refs(written) if ref.escaped}
        return literals | {held for literal in literals if (held := _json_string_held(literal)) is not None}
    if isinstance(written, dict):
        written = list(written.values())
    if not isinstance(written, list):
        return set()
    return {literal for item in written for literal in _escaped_literals(item)}


def _json_string_held(text: str) -> str | None:
    """What ``text`` reads as inside a JSON string, or None when it cannot sit in one."""
    try:
        return json.loads(f'"{text}"')
    except ValueError:
        return None


def _join_api_url(base_url: str, endpoint: str) -> str:
    """Join a relative API endpoint onto ``base_url`` with a single slash, preserving full HTTP(S) overrides."""
    if endpoint.lower().startswith(("http://", "https://")):
        return endpoint
    if not endpoint or endpoint.startswith(("?", "#")):
        return f"{base_url}{endpoint}"
    return f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"


_MAX_API_REDIRECTS = 10
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_REDIRECT_DROP_HEADERS = frozenset({"cookie"})
_CROSS_ORIGIN_STRIP_HEADERS = frozenset({"authorization", "proxy-authorization", "cookie", "host"})
_BODY_HEADERS = frozenset({"content-length", "content-type", "transfer-encoding"})


def _redirect_location(response: requests.Response) -> str | None:
    if response.status_code not in _REDIRECT_STATUSES:
        return None
    for name, value in response.headers.items():
        if name.lower() == "location":
            target = value.strip()
            return target or None
    return None


def _strip_headers(headers: dict[str, str], drop: frozenset[str], *, drop_secrets: bool = False) -> dict[str, str]:
    return {
        k: v for k, v in headers.items()
        if k.lower() not in drop and (not drop_secrets or not is_secret_name(k))
    }


def _changes_to_get(status_code: int, method: str) -> bool:
    return (status_code == 303 and method != "HEAD") or (status_code in (301, 302) and method == "POST")


def _next_redirect_request(
    status_code: int, method: str, current_url: str, next_url: str, headers: dict[str, str], payload: bytes | None,
) -> tuple[str, dict[str, str], bytes | None, bool]:
    next_method = method.upper()
    # Match requests.Session.resolve_redirects: drop explicit Cookie so updated jar cookies are sent.
    next_headers = _strip_headers(headers, _REDIRECT_DROP_HEADERS)
    next_payload = payload
    if _changes_to_get(status_code, next_method):
        next_method = "GET"
        next_payload = None
        next_headers = _strip_headers(next_headers, _BODY_HEADERS)
    origin_before, origin_after = url_origin(current_url), url_origin(next_url)
    cross_origin = origin_before is None or origin_before != origin_after
    if cross_origin:
        next_headers = _strip_headers(next_headers, _CROSS_ORIGIN_STRIP_HEADERS, drop_secrets=True)
    return next_method, next_headers, next_payload, cross_origin


def _answer_ms(response: requests.Response) -> float:
    """Milliseconds until the answer's headers arrived, over every redirect hop, as ``_send_api_request`` follows each itself."""
    waited = sum((hop.elapsed for hop in response.history), response.elapsed)
    return round(waited.total_seconds() * 1000, 3)


def _send_api_request(
    config: Any, method: str, url: str, headers: Mapping[str, str], payload: bytes | None, timeout: int,
) -> requests.Response:
    """Execute an HTTP request, checking every redirect hop against caller policy and stripping cross-origin credentials."""
    current_url, current_method, current_headers, current_payload = url, method, dict(headers), payload
    cookies = requests.cookies.RequestsCookieJar()
    history: list[requests.Response] = []
    deadline = time.monotonic() + timeout
    addresses = refuse_private_target(config, current_url)
    for hop in range(_MAX_API_REDIRECTS + 1):
        hop_timeout: float = timeout if hop == 0 else deadline - time.monotonic()
        if hop > 0 and hop_timeout <= 0:
            raise OpticsError(Code.E0401, message=f"API request to {url} timed out while following redirects")
        with open_api_session(config, addresses, cookies) as session:
            response = session.request(
                current_method,
                current_url,
                headers=current_headers,
                data=current_payload,
                timeout=hop_timeout,
                allow_redirects=False,
            )
            cookies = session.cookies
        location = _redirect_location(response)
        if location is None:
            if history:
                response.history = history
            return response
        response.close()
        history.append(response)
        if hop == _MAX_API_REDIRECTS:
            raise OpticsError(Code.E0401, message=f"API request to {url} exceeded {_MAX_API_REDIRECTS} redirects")
        next_url = urljoin(current_url, location)
        addresses = refuse_private_target(config, next_url)
        current_method, current_headers, current_payload, cross_origin = _next_redirect_request(
            response.status_code, current_method, current_url, next_url, current_headers, current_payload,
        )
        if cross_origin:
            cookies = requests.cookies.RequestsCookieJar()
        current_url = next_url
    raise AssertionError("unreachable")  # pragma: no cover
