import ast
import re
import os
import inspect
import types
import keyword as keyword_module
import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from functools import lru_cache
from collections.abc import Iterable, Mapping
from typing import Dict, List, Tuple, Optional, Any, Iterator
import logging
import pandas as pd
import json
from urllib.parse import unquote

from optics_framework.common import safe_fs
from optics_framework.common.utils import VarRef, split_store_as, substitute_vars, var_refs, whole_var_name
from optics_framework.common.config_handler import BASE_KEY, env_names, load_project_yaml, mask_env_defaults
from optics_framework.common.logging_config import is_secret_entry, is_secret_name
from optics_framework.common.runner.data_reader import CSVDataReader, YAMLDataReader, is_elements_header
from optics_framework.common.runner.step_params import defined_variables
from optics_framework.common.models import parse_popup_rules
from optics_framework.helper.execute import merge_project_popup_rules

_KWARG = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.DOTALL)


@lru_cache(maxsize=None)
def _sdk_parameters(method_name: str) -> Optional[frozenset]:
    """Parameter names of the Optics SDK method a generated step calls, or None if unknown."""
    try:
        from optics_framework.optics import Optics  # deferred: pulls in the vision stack
    except ImportError:
        return None
    method = getattr(Optics, method_name, None)
    if method is None:
        return None
    try:
        return frozenset(inspect.signature(method).parameters) - {"self"}
    except (TypeError, ValueError):
        return None


_POSITIONAL = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)


@lru_cache(maxsize=None)
def _positional_names(method_name: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """The positional parameter names of the runner keyword and of the Optics SDK method a step calls."""
    try:
        from optics_framework.api.keywords import KEYWORD_SOURCES  # deferred: pulls in the vision stack
        from optics_framework.optics import Optics
    except ImportError:
        return (), ()

    def names(method: Any) -> Tuple[str, ...]:
        try:
            parameters = inspect.signature(method).parameters.values()
        except (TypeError, ValueError):
            return ()
        return tuple(p.name for p in parameters if p.name != "self" and p.kind in _POSITIONAL)

    runner = next((getattr(source, method_name) for source in KEYWORD_SOURCES if hasattr(source, method_name)), None)
    sdk = getattr(Optics, method_name, None)
    return (names(runner) if runner else ()), (names(sdk) if sdk else ())


def _positions_to_names(method_name: str, count: int, accepted: Optional[frozenset]) -> Tuple[int, Tuple[str, ...]]:
    """Where a step's positional values stop lining up with the SDK method, and the runner names to pass them by.

    A runner step binds its values by the keyword's positional order; where the SDK method takes the same
    parameter at another position (its added params are keyword-only), the values from there on go by name.
    """
    runner, sdk = _positional_names(method_name)
    if accepted is None:
        return count, ()
    for i in range(min(count, len(runner))):
        if runner[i] in accepted and (i >= len(sdk) or sdk[i] != runner[i]):
            rest = runner[i:count]
            return (i, rest) if len(rest) == count - i and all(name in accepted for name in rest) else (count, ())
    return count, ()


def _keyword_argument(param: str, accepted: Optional[frozenset]) -> Optional[Tuple[str, str]]:
    """Split ``name=value`` when ``name`` is a parameter of the target method.

    Locators such as ``css=#login`` or ``text=Login`` also look like ``name=value``
    but are the step's element, so they stay positional. The value is passed as the runner
    passes it: the YAML reader has already dropped one layer of quotes, a CSV cell none.
    """
    match = _KWARG.match(param)
    if not match or (accepted is not None and match.group(1) not in accepted):
        return None
    if not match.group(1).isidentifier() or keyword_module.iskeyword(match.group(1)):
        return None
    name, value = match.groups()
    return name, value

_OUTPUT_VARIABLE_PARAMS = {"evaluate": "param1", "date_evaluate": "param1", "read_data": "element"}

TestCaseKey = "Test Cases"

_CONFIG_SECTIONS = {
    "driver_sources": [],
    "elements_sources": [],
    "text_detection": [],
    "image_detection": [],
    "popup_rules": [],
    "permissions": {},
}
_PYTEST_RESERVED = frozenset(
    {"str", "os", "pytest", "Optics", "load_config", "resolve_config_file", "optics", "CONFIG", "ELEMENTS",
     "POPUP_MODULES", "SESSION_DATA", "PROJECT_PATH", "EXECUTION_OUTPUT_PATH"}
)
_ROBOT_ESCAPES = {"\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_ROBOT_CONTROL_WORDS = frozenset(
    {"FOR", "END", "IF", "ELSE", "ELSE IF", "WHILE", "TRY", "EXCEPT", "FINALLY", "BREAK", "CONTINUE", "RETURN", "VAR", "GROUP"}
)


@dataclass(frozen=True)
class _Arg:
    """One step argument: an element name, a named argument or a positional literal."""

    value: str
    name: str | None = None
    element: bool = False
    looks_named: bool = False
    runtime: bool = False
    fallback: bool = False
    inline: tuple[tuple[str, bool], ...] = ()


class _Identifiers:
    """Maps free-text project names to unique, valid Python identifiers."""

    def __init__(self, reserved: frozenset = frozenset()):
        self._taken = set(reserved)
        self._assigned: dict[tuple[str, str], str] = {}

    def module(self, name: Any) -> str:
        return self._identifier("module", str(name))

    def test(self, name: Any) -> str:
        return self._identifier("test", f"test {name}")

    def _identifier(self, kind: str, text: str) -> str:
        if (kind, text) not in self._assigned:
            base = _identifier_base(text)
            candidate, n = base, 2
            while candidate in self._taken:
                candidate, n = f"{base}_{n}", n + 1
            self._taken.add(candidate)
            self._assigned[(kind, text)] = candidate
        return self._assigned[(kind, text)]


def _identifier_base(text: str) -> str:
    words = "_".join(unicodedata.normalize("NFKC", text).lower().split())
    base = "".join(c if f"_{c}".isidentifier() else "_" for c in words)
    if not base.isidentifier() or keyword_module.iskeyword(base):
        base = f"_{base}"
    return base


def _plain(value: Any) -> Any:
    """Reduce YAML data to JSON types so every value has a literal form."""
    return json.loads(json.dumps(value, default=str, allow_nan=False))


def _python_literal(value: Any) -> str:
    return repr(_plain(value))


def _robot_cell(value: str) -> str:
    """Encode ``value`` as one Robot Framework data cell that reads back as exactly ``value``."""
    if not value:
        return "${EMPTY}"
    cell = "".join(_ROBOT_ESCAPES.get(c, c if c.isprintable() else _robot_codepoint(c)) for c in value)
    cell = re.sub(r"[$@&%]\{", lambda m: "\\" + m.group(), cell)
    cell = re.sub(r"^ | $|(?<= ) ", r"\\x20", cell)
    if cell[0] in "#|[" or cell == "..." or cell in _ROBOT_CONTROL_WORDS:
        cell = "\\" + cell
    return cell


def _robot_codepoint(char: str) -> str:
    code = ord(char)
    if code < 0x100:
        return f"\\x{code:02x}"
    return f"\\u{code:04x}" if code < 0x10000 else f"\\U{code:08x}"


logger = logging.getLogger(__name__)

# Type aliases for clarity
TestCases = Dict[str, List[str]]
Modules = Dict[str, List[Tuple[str, List[str]]]]
Elements = Dict[str, str | List[str]]
Config = Dict


class TestFrameworkGenerator(ABC):
    """Abstract base class for generating test framework code."""

    def __init__(self, keep_secrets: bool = False):
        self.logger = logging.getLogger(__name__)
        self.keep_secrets = keep_secrets

    @abstractmethod
    def generate(
        self,
        test_cases: TestCases,
        modules: Modules,
        elements: Elements,
        config: Config,
    ) -> str:
        pass

    def _method_name(self, keyword: str) -> str:
        method = "_".join(keyword.lower().split())
        if not method.isidentifier() or keyword_module.iskeyword(method) or method.startswith("_"):
            raise ValueError(f"'{keyword}' is not a keyword name.")
        return method

    def _sanitize_config(self, config: Config) -> Config:
        """Redact literal secret values while keeping ``${ENV_VAR}`` references intact."""
        if self.keep_secrets:
            return dict(config)
        redacted: List[str] = []
        sanitized = {
            key: value if key == "popup_rules" else _redact_config_value(value, str(key), str(key), redacted)
            for key, value in config.items()
        }
        if redacted:
            self.logger.warning(
                "Redacted secret value(s) in generated config (%s); use ${ENV_VAR} in config.yaml "
                "so generated tests read credentials from the environment (pass --keep-secrets to retain literals).",
                ", ".join(redacted),
            )
        return sanitized

    def _arguments(
        self, params: list[str], elements: Mapping[str, Any], method_name: str, runtime_names: frozenset[str] | None = None,
    ) -> list[_Arg]:
        written = _written_args(params, method_name)
        first_named = next((i for i, arg in enumerate(written) if arg.name is not None), len(written))
        by_name_from, names = _positions_to_names(method_name, first_named, _sdk_parameters(method_name))
        resolved = []
        for i, arg in enumerate(written):
            item = _resolve_argument(arg, i, method_name, elements, runtime_names)
            if by_name_from <= i < first_named:
                item = replace(item, name=names[i - by_name_from], looks_named=False)
            resolved.append(item)
        return resolved


def _written_args(params: list[str], method_name: str) -> list[_Arg]:
    accepted = _sdk_parameters(method_name)
    kwargs = [_keyword_argument(param, accepted) for param in params]
    # In `Enter Text text=Email hello`, `text=Email` is the locator.
    first_named = len(params)
    while first_named and kwargs[first_named - 1]:
        first_named -= 1
    return [
        _Arg(kwarg[1], name=kwarg[0]) if i >= first_named and kwarg
        else _Arg(param, looks_named=bool(kwarg) and accepted is not None)
        for i, (param, kwarg) in enumerate(zip(params, kwargs))
    ]


def _is_output(arg: _Arg, position: int, method_name: str) -> bool:
    parameter = _OUTPUT_VARIABLE_PARAMS.get(method_name)
    return parameter is not None and (arg.name == parameter or (arg.name is None and position == 0))


@lru_cache(maxsize=None)
def _runner_keyword(method_name: str) -> Any:
    """The runner keyword a step names, read only for its params and the names it declares; None when no API class has it."""
    try:
        from optics_framework.api.keywords import KEYWORD_SOURCES  # deferred: pulls in the vision stack
    except ImportError:
        return None
    source = next((source for source in KEYWORD_SOURCES if hasattr(source, method_name)), None)
    return types.MethodType(getattr(source, method_name), source) if source else None


def _names_set_by(keyword: str, params: list[str]) -> frozenset[str]:
    """The names a step sets as it runs: its store_as and the variables its keyword declares, as the runner counts them."""
    return frozenset(defined_variables(_runner_keyword("_".join(keyword.lower().split())), params))


_RUNS_MODULES = frozenset({"run_loop", "condition"})


def _modules_run_by(keyword: str, params: list[str]) -> list[str]:
    """The modules a step may run: Run Loop's first param, and each param of Condition that names one (a condition or
    a target), its leading ``!`` aside."""
    method = "_".join(keyword.lower().split())
    if method not in _RUNS_MODULES:
        return []
    written, _ = split_store_as(params)
    # Run Loop's other params are a count or variables and their values, never a module.
    candidates = written[:1] if method == "run_loop" else written
    return [str(param).removeprefix("target=").strip().lstrip("!").strip() for param in candidates]


@dataclass(frozen=True)
class _RunTimeNames:
    """The names a step reads from the session: those every path reaching it sets, and those a path may set over a
    value the project's elements seed the session with, so the session holds one whichever path ran."""

    before: Mapping[tuple[str, int], frozenset[str]]
    maybe: Mapping[tuple[str, int], frozenset[str]]
    seeded: frozenset[str]
    everything: frozenset[str]

    def at(self, module: str, index: int) -> frozenset[str]:
        # A step no test reaches (a module only a popup rule, Run Loop or Condition runs) may follow any step.
        key = (module, index)
        if key not in self.before:
            return self.everything
        return self.before[key] | (self.maybe[key] & self.seeded)


class _NameWalk:
    """Walks modules as the runner runs them, recording the names set before each step it reaches."""

    def __init__(self, modules: "Modules") -> None:
        self.steps_of = {name: [(keyword, params) for keyword, params in steps] for name, steps in modules.items()}
        self.before: dict[tuple[str, int], frozenset[str]] = {}
        self.maybe: dict[tuple[str, int], frozenset[str]] = {}
        self.everything = frozenset(
            name for steps in self.steps_of.values() for keyword, params in steps if keyword not in self.steps_of
            for name in _names_set_by(keyword, params)
        )

    def run(self, name: str, current: frozenset[str], reached: bool, running: frozenset[str] = frozenset()) -> frozenset[str]:
        """The names set once module ``name`` has run after ``current`` was set; a module already running is skipped."""
        if name not in self.steps_of or name in running:
            return current
        return self._steps(name, current, running | {name}, reached)

    def _steps(self, name: str, current: frozenset[str], running: frozenset[str], reached: bool) -> frozenset[str]:
        # A module that only a popup rule, Run Loop or Condition runs adds its names without marking its steps reached.
        for index, (keyword, params) in enumerate(self.steps_of[name]):
            if reached:
                # A generated module runs the same code on every path, so a name counts only if each path sets it.
                key = (name, index)
                self.before[key] = self.before[key] & current if key in self.before else current
                self.maybe[key] = self.maybe.get(key, frozenset()) | current
            if keyword in self.steps_of:
                current = self.run(keyword, current, reached, running)
                continue
            current |= _names_set_by(keyword, params)
            for target in _modules_run_by(keyword, params):
                # A target named by a variable is known only at run time, so it may be any module.
                current = current | self.everything if whole_var_name(target) else self.run(target, current, False, running)
        return current


def _run_time_names(
    test_cases: "TestCases", modules: "Modules", elements: "Elements", config: "Config", one_session: bool,
) -> _RunTimeNames:
    """Walk the test cases in order, as the runner does, so a name counts only after a step it reaches sets it.

    With ``one_session``, as in the runner and a generated pytest module, a name set by an earlier test counts in a
    later one; a generated Robot suite opens a session per test, so there each test starts again. A module that several
    paths reach counts the names every one of them sets, and those any of them sets over a seeded element value; a
    popup rule's module may run before any step."""
    walk = _NameWalk(modules)
    popups: frozenset[str] = frozenset()
    for rule in config.get("popup_rules") or []:
        action = rule.get("action") or {}
        if action.get("type") == "module":
            popups = walk.run(str(action.get("target")), popups, reached=False)
    current = popups
    for module_names in test_cases.values():
        current = current if one_session else popups
        for module in module_names:
            current = walk.run(module, current, reached=True)
    # The generated suite seeds its session with each element that has a value (_session_data).
    seeded = frozenset(
        name for name, value in elements.items()
        if any(item not in (None, "") for item in (value if isinstance(value, list) else [value]))
    )
    return _RunTimeNames(walk.before, walk.maybe, seeded, walk.everything)


@lru_cache(maxsize=None)
def _fallback_parameters(method_name: str) -> tuple[tuple[str, ...], frozenset[str]]:
    from optics_framework.optics import Optics, _extract_fallback_keys

    method = getattr(Optics, method_name, None)
    if method is None:
        return (), frozenset()
    positional = tuple(name for name in inspect.signature(method).parameters if name != "self")
    return positional, frozenset(_extract_fallback_keys(method))


def _resolve_argument(
    arg: _Arg, position: int, method: str, elements: Mapping[str, Any], runtime_names: frozenset[str] | None,
) -> _Arg:
    if _is_output(arg, position, method):
        return arg

    runtime_names = runtime_names or frozenset()
    if method == "evaluate":
        _validate_expression(arg.value, elements, runtime_names)
        return arg

    name = whole_var_name(arg.value)
    if name in runtime_names:
        positional, fallback = _fallback_parameters(method)
        parameter = arg.name or (positional[position] if position < len(positional) else None)
        return _Arg(name, name=arg.name, runtime=True, fallback=parameter in fallback)
    if name is None:
        return _resolve_inline_argument(arg, method, elements, runtime_names)
    if name not in elements:
        raise ValueError(f"Element '{name}' not found in elements.")
    return arg if arg.name else _Arg(name, element=True)


def _validate_expression(value: str, elements: Mapping[str, Any], runtime_names: frozenset[str]) -> None:
    refs = tuple(var_refs(value))
    marker = "_optics_reference"
    if refs:
        _validate_refs(refs, elements, runtime_names)
        # Two substitutions can surround arbitrary text with quotes at execution time.
        if len(refs) > 1 or refs[0].escaped:
            return
        while marker in value:
            marker += "_"
        value = substitute_vars(value, lambda ref: marker)
    try:
        tree = ast.parse(value.strip(), mode="eval")
    except (SyntaxError, ValueError):
        return
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and not (refs and marker in node.id) and node.id not in elements and node.id not in runtime_names:
            raise ValueError(f"Element '{node.id}' not found in elements.")


def _resolve_inline_argument(arg: _Arg, method: str, elements: Mapping[str, Any], runtime_names: frozenset[str]) -> _Arg:
    if method in {"condition", "read_data"}:
        return arg
    refs = tuple(var_refs(arg.value))
    _validate_refs(refs, elements, runtime_names)
    if not any(ref.escaped or ref.name.strip() in runtime_names for ref in refs):
        return arg
    return _Arg(arg.value, name=arg.name, inline=_inline_parts(arg.value, refs))


def _validate_refs(refs: Iterable[VarRef], elements: Mapping[str, Any], runtime_names: frozenset[str]) -> None:
    for ref in refs:
        name = ref.name.strip()
        if not ref.escaped and name not in runtime_names and name not in elements:
            raise ValueError(f"Element '{name}' not found in elements.")


def _inline_parts(text: str, refs: Iterable[VarRef]) -> tuple[tuple[str, bool], ...]:
    parts = []
    start = 0
    for ref in refs:
        end = ref.start - int(ref.escaped)
        if end > start:
            parts.append((text[start:end], False))
        parts.append((text[ref.start:ref.end] if ref.escaped else ref.name.strip(), not ref.escaped))
        start = ref.end
    if start < len(text):
        parts.append((text[start:], False))
    return tuple(parts)


def _session_data(modules: Modules, elements: Elements, config: Config) -> Dict[str, Any]:
    """Seed variables for runtime expressions and modules that popup rules may call."""
    popup_modules = any((rule.get("action") or {}).get("type") == "module" for rule in config.get("popup_rules") or [])
    if not popup_modules and not elements:
        return {}
    named = {
        name: [str(v) for v in (value if isinstance(value, list) else [value]) if v not in (None, "")]
        for name, value in elements.items()
    }
    return {
        "modules": {name: [[keyword, list(params)] for keyword, params in steps]
                    for name, steps in modules.items()} if popup_modules else {},
        "elements": {name: values for name, values in named.items() if values},
    }


_PYTEST_HEADER = """# Auto-generated by generate.py. Do not edit manually.
import os
import pytest
from optics_framework.optics import Optics
from optics_framework.common.config_handler import resolve_config_file
from optics_framework.common.utils import load_config
"""
_PYTEST_SETUP = """@pytest.fixture(scope='module')
def optics():
    optics = Optics()
    optics.setup(config=CONFIG)
{session}    yield optics
    optics.quit()
"""
_PYTEST_SESSION_SETUP = """    for name, steps in SESSION_DATA['modules'].items():
        optics.add_module(name, steps)
    for name, values in SESSION_DATA['elements'].items():
        for value in values:
            optics.add_element(name, value)
"""


class PytestGenerator(TestFrameworkGenerator):
    """Generator for pytest-compatible test code."""

    def generate(
        self,
        test_cases: TestCases,
        modules: Modules,
        elements: Elements,
        config: Config,
    ) -> str:
        names = _Identifiers(_PYTEST_RESERVED)
        runtime_names = _run_time_names(test_cases, modules, elements, config, one_session=True)
        session = _session_data(modules, elements, config)
        code_parts = [
            _PYTEST_HEADER,
            self._generate_config(config),
            self._generate_elements(elements),
            *([f"SESSION_DATA = {_python_literal(session)}\n"] if session else []),
            _PYTEST_SETUP.format(session=_PYTEST_SESSION_SETUP if session else ""),
            "# Module functions\n",
        ]
        module_funcs = {name: names.module(name) for name in modules}
        for module_name, steps in modules.items():
            code_parts.append(
                self._generate_module_function(module_name, module_funcs, steps, elements, runtime_names)
            )
        code_parts.append("# Test functions\n")
        for test_case_name, module_names in test_cases.items():
            code_parts.append(
                self._generate_test_function(
                    names.test(test_case_name), [names.module(m) for m in module_names]
                )
            )
        return "\n".join(code_parts)

    def _generate_config(self, config: Config) -> str:
        sanitized = self._sanitize_config(config)
        return "\n".join(
            [
                "# Get project path and setup execution output path",
                "PROJECT_PATH = os.path.dirname(os.path.abspath(__file__))",
                "EXECUTION_OUTPUT_PATH = os.environ.get('EXEC_OUTPUT', os.path.join(PROJECT_PATH, 'execution_outputs'))",
                "os.makedirs(EXECUTION_OUTPUT_PATH, exist_ok=True)",
                "",
                "CONFIG = {",
                *(f"    {key!r}: {_python_literal(sanitized.get(key) or empty)}," for key, empty in _CONFIG_SECTIONS.items()),
                "    'execution_output_path': EXECUTION_OUTPUT_PATH,",
                "    'project_path': PROJECT_PATH,",
                "    'event_attributes_json': os.environ.get('MOZARK_ATTRIBUTES_JSON'),",
                "}\n",
                "# Expand ${ENV_VAR} references in project config before merging TEST_SESSION_ENV_VARIABLES",
                "CONFIG = load_config(resolve_config_file(CONFIG))",
                "",
            ]
        )

    def _generate_elements(self, elements: Elements) -> str:
        lines = ["ELEMENTS = {"]
        for name, value in elements.items():
            lines.append(f"    {_python_literal(name)}: {_python_literal(value)},")
        lines.append("}\n")
        return "\n".join(lines)

    def _resolve_params(
        self, params: list[str], elements: Elements, method_name: str, runtime_names: frozenset[str] | None = None,
    ) -> list[str]:
        return [self._render(arg) for arg in self._arguments(params, elements, method_name, runtime_names)]

    @staticmethod
    def _render(arg: _Arg) -> str:
        if arg.element:
            value = f"ELEMENTS[{_python_literal(arg.value)}]"
        elif arg.runtime:
            value = f"optics.get_element_value({_python_literal(arg.value)})"
            if not arg.fallback:
                value += "[0]"
        elif arg.inline:
            value = " + ".join(
                f"str(optics.get_element_value({_python_literal(part)})[0])" if lookup else _python_literal(part)
                for part, lookup in arg.inline
            )
        else:
            value = _python_literal(arg.value)
        return f"{arg.name}={value}" if arg.name else value

    def _generate_module_function(
        self,
        module_name: str,
        module_funcs: Mapping[str, str],
        steps: List[Tuple[str, List[str]]],
        elements: Elements,
        runtime_names: _RunTimeNames,
    ) -> str:
        lines = [f"def {module_funcs[module_name]}(optics: Optics) -> None:"]
        for index, (keyword, params) in enumerate(steps):
            if keyword in module_funcs:
                lines.append(f"    {module_funcs[keyword]}(optics)")
                continue
            method_name = self._method_name(keyword)
            written, store_as = split_store_as(params)
            args = self._resolve_params(written, elements, method_name, runtime_names.at(module_name, index))
            if store_as is None:
                lines.append(f"    optics.{method_name}({', '.join(args)})")
            else:
                # One call stores the result, so a secret it returns is masked before any line logs it.
                stored = [_python_literal(" ".join(keyword.split())), *args, f"store_as={_python_literal(store_as)}"]
                lines.append(f"    optics.run_and_store({', '.join(stored)})")
        return "\n".join(lines) + "\n"

    def _generate_test_function(self, func_name: str, module_funcs: list[str]) -> str:
        lines = [f"def {func_name}(optics):"]
        lines.extend(f"    {module_func}(optics)" for module_func in module_funcs)
        return "\n".join(lines) + "\n"


class RobotGenerator(TestFrameworkGenerator):
    """Generator for Robot Framework-compatible test code."""

    def generate(
        self,
        test_cases: TestCases,
        modules: Modules,
        elements: Elements,
        config: Config,
    ) -> str:
        names = _Identifiers()
        keys = {name: names.module(name) for name in elements}
        runtime_names = _run_time_names(test_cases, modules, elements, config, one_session=False)
        session = _session_data(modules, elements, config)
        code_parts = [
            self._generate_header(),
            self._generate_variables(elements, keys, config, session),
            self._generate_test_cases(test_cases),
            self._generate_keywords(modules, keys, session, runtime_names),
        ]
        return "\n".join(code_parts)

    def _generate_header(self) -> str:
        return "\n".join(
            [
                "*** Settings ***",
                "Library    optics_framework.optics.Optics",
                "Library    Collections",
                "Library    optics_framework.common.utils",
                "",
            ]
        )

    def _transform_config_structure(self, config: Config) -> Dict[str, Any]:
        """Keep the config sections Optics setup reads, dropping empty optional ones."""
        sanitized = self._sanitize_config(config)
        transformed = {
            "driver_sources": sanitized.get('driver_sources', []),
            "elements_sources": sanitized.get('elements_sources', []),
        }
        if sanitized.get('image_detection'):
            transformed["image_detection"] = sanitized.get('image_detection', [])
        if sanitized.get('text_detection'):
            transformed["text_detection"] = sanitized.get('text_detection', [])
        if sanitized.get('execution_output_path'):
            transformed["execution_output_path"] = sanitized.get('execution_output_path')
        for key in ("popup_rules", "permissions"):
            if sanitized.get(key):
                transformed[key] = sanitized[key]
        return transformed

    def _generate_variables(self, elements: Elements, keys: dict[str, str], config: Config, session: Dict[str, Any]) -> str:
        lists = {name: f"LOCATORS_{n}" for n, name in enumerate(
            (name for name, value in elements.items() if isinstance(value, list)), 1)}
        lines = ["*** Variables ***"]
        lines.extend(f"@{{{var}}}=    " + "    ".join(map(_robot_cell, map(str, elements[name])))
                     for name, var in lists.items())
        lines.append("&{ELEMENTS}=")
        for name, value in elements.items():
            if name in lists:
                cell = f"${{{lists[name]}}}"
            elif value:
                cell = _robot_cell(str(value))
            else:
                cell = ""
            lines.append(f"...    {keys[name]}={cell}")
        lines.append("")
        config_json = json.dumps(_plain(self._transform_config_structure(config)), separators=(',', ':'))
        lines.extend([f"${{OPTICS_CONFIG_JSON}}=    {_robot_cell(config_json)}", ""])
        if session:
            session_json = json.dumps(_plain(session), separators=(",", ":"))
            lines.extend([f"${{OPTICS_SESSION_JSON}}=    {_robot_cell(session_json)}", ""])
        return "\n".join(lines)

    def _generate_test_cases(self, test_cases: TestCases) -> str:
        lines = ["*** Test Cases ***"]
        for test_case_name, module_names in test_cases.items():
            lines.append(_robot_cell(str(test_case_name)))
            lines.append("    [Setup]    Setup Optics")
            lines.extend(f"    {_robot_cell(str(module_name))}" for module_name in module_names)
            lines.append("    [Teardown]    Quit Optics")
            lines.append("")
        return "\n".join(lines)

    def _resolve_params(
        self, params: list[str], keys: dict[str, str], method_name: str,
        runtime_names: frozenset[str] | None = None, lines: list[str] | None = None, free_named: bool = False,
    ) -> list[str]:
        return [
            self._render_parameter(arg, keys, i, lines, free_named)
            for i, arg in enumerate(self._arguments(params, keys, method_name, runtime_names))
        ]

    def _render_parameter(self, arg: _Arg, keys: dict[str, str], index: int, lines: list[str] | None, free_named: bool) -> str:
        if lines is None or not (arg.runtime or arg.inline):
            return self._render(arg, keys, free_named)
        if arg.runtime:
            variable = f"${{optics_runtime_{index}}}"
            lines.append(f"    {variable}=    Get Element Value    {_robot_cell(arg.value)}")
            value = variable if arg.fallback else f"{variable}[0]"
        else:
            value = self._render_inline(arg, index, lines)
        return f"{arg.name}={value}" if arg.name else value

    @staticmethod
    def _render_inline(arg: _Arg, index: int, lines: list[str]) -> str:
        parts = []
        for part_index, (part, lookup) in enumerate(arg.inline):
            if lookup:
                variable = f"${{optics_runtime_{index}_{part_index}}}"
                lines.append(f"    {variable}=    Get Element Value    {_robot_cell(part)}")
                parts.append(f"{variable}[0]")
            else:
                parts.append(_robot_cell(part).replace("=", r"\=", 1))
        value = f"${{optics_text_{index}}}"
        lines.append(f"    {value}=    BuiltIn.Catenate    SEPARATOR=${{EMPTY}}    " + "    ".join(parts))
        return value

    @staticmethod
    def _render(arg: _Arg, keys: dict[str, str], free_named: bool = False) -> str:
        if arg.element:
            element = f"${{ELEMENTS}}[{keys[arg.value]}]"
            return f"{arg.name}={element}" if arg.name else element
        if arg.name:
            return f"{arg.name}={_robot_cell(arg.value)}"
        cell = _robot_cell(arg.value)
        # The name part is an identifier, so the first "=" is the one Robot would split on. A keyword that takes free
        # named arguments, as Run And Store does, splits on the first "=" left unescaped, so there every one is escaped.
        if free_named:
            return cell.replace("=", "\\=")
        return cell.replace("=", "\\=", 1) if arg.looks_named else cell

    def _generate_keywords(
        self, modules: Modules, keys: dict[str, str], session: Dict[str, Any], runtime_names: _RunTimeNames,
    ) -> str:
        lines = [
            "*** Keywords ***",
            "Setup Optics",
            "    ${config}=    BuiltIn.Evaluate    optics_framework.common.config_handler.resolve_config_file(json.loads($OPTICS_CONFIG_JSON))    modules=json,optics_framework.common.config_handler",
            "    Set To Dictionary    ${config}    project_path=${EXECDIR}",
            "    Setup    config=${config}",
            *(self._session_setup() if session else []),
            "",
            "Quit Optics",
            "    Quit",
            "",
        ]
        for module_name, steps in modules.items():
            lines.append(_robot_cell(str(module_name)))
            for index, (keyword, params) in enumerate(steps):
                method = self._method_name(keyword)
                name = " ".join(keyword.split())
                if method == "evaluate" and keyword not in modules:
                    # Robot also has a built-in Evaluate with a different signature.
                    name = "optics_framework.optics.Optics.Evaluate"
                written, store_as = split_store_as(params)
                args = self._resolve_params(written, keys, method, runtime_names.at(module_name, index), lines, store_as is not None)
                if store_as is None:
                    cells = [_robot_cell(name), *args]
                else:
                    # One call stores the result, so a secret it returns is masked before any line logs it.
                    cells = ["Run And Store", _robot_cell(" ".join(keyword.split())), *args, f"store_as={_robot_cell(store_as)}"]
                lines.append("    " + "    ".join(cells))
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _session_setup() -> List[str]:
        return [
            "    ${session_data}=    BuiltIn.Evaluate    json.loads($OPTICS_SESSION_JSON)    modules=json",
            "    FOR    ${name}    ${steps}    IN    &{session_data}[modules]",
            "        Add Module    ${name}    ${steps}",
            "    END",
            "    FOR    ${name}    ${values}    IN    &{session_data}[elements]",
            "        FOR    ${value}    IN    @{values}",
            "            Add Element    ${name}    ${value}",
            "        END",
            "    END",
        ]


class FileWriter:
    """Writes generated code and requirements under a generated folder, never through a symlink."""

    def write(
        self, folder_path: str, filename: str, content: str, framework: str
    ) -> None:
        output_file = safe_fs.write_text(
            os.path.join(folder_path, "Tests", filename), content, root=folder_path
        )
        logger.info(f"Generated test file: {output_file}")
        requirements = [
            "optics-framework",
            "Appium-Python-Client",
            "pytest" if framework == "pytest" else "robotframework",
            "easyocr",
            "airhand",
            "pytest-tagging",
        ]
        requirements_file = safe_fs.write_text(
            os.path.join(folder_path, "requirements.txt"), "\n".join(requirements) + "\n", root=folder_path
        )
        logger.info(f"Generated requirements file: {requirements_file}")

    def copy_input_templates(self, source_folder: str, generated_folder: str) -> None:
        """Copy ``input_templates`` into ``generated/Tests/`` if the project has one."""
        input_templates_path = os.path.join(source_folder, "input_templates")
        if not os.path.isdir(input_templates_path):
            logger.debug("No input_templates folder found - skipping copy")
            return
        try:
            destination = safe_fs.replace_tree(
                input_templates_path, os.path.join(generated_folder, "Tests", "input_templates"), generated_folder
            )
        except OSError as e:
            logger.exception(f"Failed to copy input_templates folder: {e}")
            return
        logger.info(f"Copied input_templates folder to: {destination}")


def detect_file_type(file_path: str) -> Optional[Tuple[str, str]]:
    """Detect file type and content type (test_cases, modules, elements, config)."""
    if not os.path.exists(file_path):
        return None

    extension = os.path.splitext(file_path)[1].lower()
    if extension == ".csv":
        return _detect_csv_type(file_path)
    if extension in [".yaml", ".yml"]:
        return _detect_yaml_type(file_path)
    return None


def _detect_csv_type(file_path: str) -> Optional[Tuple[str, str]]:
    try:
        df = pd.read_csv(file_path, nrows=1)
        headers = [h.strip().lower() for h in df.columns]
        if "test_case" in headers and "test_step" in headers:
            return "csv", "test_cases"
        if "module_name" in headers and "module_step" in headers:
            return "csv", "modules"
        if is_elements_header(set(headers)):
            return "csv", "elements"
    except Exception as e:
        logger.exception(f"Error reading CSV {file_path}: {e}")
    return None


def _detect_yaml_type(file_path: str) -> Optional[Tuple[str, str]]:
    try:
        data = load_project_yaml(file_path) or {}
        if os.path.basename(file_path).lower() == "config.yaml":
            return "yaml", "config"
        if TestCaseKey in data:
            return "yaml", "test_cases"
        if "Modules" in data:
            return "yaml", "modules"
        if "Elements" in data:
            return "yaml", "elements"
    except Exception as e:
        logger.exception(f"Error reading YAML {file_path}: {e}")
    return None


# Directories that never hold source project files — skipped when scanning so a
# recursive walk doesn't pick up generated code, run artefacts or caches.
_SKIP_SCAN_DIRS = {"__pycache__", "generated", "execution_output"}


def _iter_project_files(folder_path: str) -> Iterator[Tuple[str, str, str]]:
    """Yield ``(file_path, file_format, content_type)`` for every recognised file.

    Walks ``folder_path`` recursively so files organised into subfolders
    (``test_cases/``, ``modules/``, ``test_data/`` — the layout ``optics init``
    scaffolds) are discovered, not only files sitting at the project root. Caches,
    generated code and run artefacts are skipped.
    """
    for root, dirs, files in os.walk(folder_path):
        dirs[:] = [
            d for d in dirs if d not in _SKIP_SCAN_DIRS and not d.startswith(".")
        ]
        for name in files:
            file_path = os.path.join(root, name)
            result = detect_file_type(file_path)
            if not result:
                continue
            file_format, content_type = result
            yield file_path, file_format, content_type


def find_all_files(folder_path: str) -> dict[str, list[str]]:
    """Find all CSV and YAML files for each content type, supporting mixed formats with priority rules."""
    files: dict[str, list[str]] = {
        "test_cases": [],
        "modules": [],
        "elements": [],
        "config": [],
    }

    # First pass: collect all files by type
    all_files_by_type: dict[str, dict[str, list[str]]] = {
        "test_cases": {"csv": [], "yaml": []},
        "modules": {"csv": [], "yaml": []},
        "elements": {"csv": [], "yaml": []},
        "config": {"csv": [], "yaml": []},
    }

    for file_path, file_format, content_type in _iter_project_files(folder_path):
        if content_type in all_files_by_type:
            all_files_by_type[content_type][file_format].append(file_path)

    # Apply merging rules:
    # - test_cases: Merge all files, raise error on conflicts
    # - modules: Merge all files, raise error on conflicts
    # - elements: Merge all files, raise error on conflicts
    # - config: Always YAML only

    # Test cases: Merge all with conflict detection
    files["test_cases"] = all_files_by_type["test_cases"]["csv"] + all_files_by_type["test_cases"]["yaml"]

    # Modules: Merge both CSV and YAML with conflict detection
    files["modules"] = all_files_by_type["modules"]["csv"] + all_files_by_type["modules"]["yaml"]

    # Elements: Merge both CSV and YAML with conflict detection
    files["elements"] = all_files_by_type["elements"]["csv"] + all_files_by_type["elements"]["yaml"]

    # Config: YAML only
    files["config"] = all_files_by_type["config"]["yaml"]

    return files


def _read_project_file(file_path: str, data_type: str) -> dict:
    """One file's test cases, modules or elements as the runner reads them; an element with one locator is a string."""
    reader = CSVDataReader() if file_path.lower().endswith(".csv") else YAMLDataReader()
    if data_type == "test_cases":
        return reader.read_test_cases(file_path)  # NOSONAR
    if data_type == "modules":
        return reader.read_modules(file_path)
    return {name: ids if len(ids) > 1 else ids[0] for name, ids in reader.read_elements(file_path).items()}


def read_mixed_data(files: list[str], data_type: str) -> dict:
    """Read and merge data from multiple CSV and YAML files with conflict detection."""
    merged_data = {}
    conflict_sources = {}  # Track which file each key came from

    for file_path in files:
        data = _read_project_file(file_path, data_type)
        # Check for conflicts and merge the data
        for key, value in data.items():
            if key in merged_data:
                # Conflict detected - raise descriptive error
                existing_source = conflict_sources[key]
                current_source = os.path.basename(file_path)
                raise ValueError(
                    f"Naming conflict detected in {data_type}: '{key}' is defined in both "
                    f"'{existing_source}' and '{current_source}'. Please use unique names "
                    f"across all {data_type} files to avoid conflicts."
                )

            merged_data[key] = value
            conflict_sources[key] = os.path.basename(file_path)

    return merged_data


# Complete ${ENV} / ${ENV:-default} bodies; malformed ${...} falls back to matching literal '${'.
_URL_ENV_USER_BODY = r"[A-Za-z_]\w*(?::-[^}/\s'\"?#\r\n]*)?\}"
_URL_ENV_QUERY_BODY = r"[A-Za-z_]\w*(?::-[^}\r\n]*)?\}"
_URL_PASSWORD = re.compile(
    rf"(://(?:\$\{{(?:{_URL_ENV_USER_BODY}|(?!{_URL_ENV_USER_BODY}))|\$\$|\$(?![{{$])|[^/\s:@'\"?#$\r\n])*:)[^/\s'\"?#]+@"
)
_QUERY_PARAM = re.compile(
    rf"([?&;]([^=&;?\s'\"<>]+)=)((?:\$\{{(?:{_URL_ENV_QUERY_BODY}|(?!{_URL_ENV_QUERY_BODY}))|\$\$|\$(?![{{$])|[^&;\s'\"<>#$])+)"
)


def _is_pure_env_ref(value: str) -> bool:
    """True when ``value`` consists strictly of env refs without literal fragments or fallback defaults."""
    return bool(env_names(value)) and mask_env_defaults(value) == value


def _redact_secret_value(value: str) -> str:
    """Preserve env var tokens while redacting literal secret fragments and ``${ENV:-default}`` fallbacks."""
    return mask_env_defaults(value) if env_names(value) else "****"


def _has_open_env_ref(prefix_text: str) -> bool:
    """True when ``prefix_text`` leaves an unclosed ``${...`` env reference open."""
    open_refs = 0
    for marker in re.findall(r"\$\$|\$\{|\}", prefix_text):
        if marker == "${":
            open_refs += 1
        elif marker == "}" and open_refs:
            open_refs -= 1
    return open_refs > 0


def _split_trailing_env_braces(prefix_text: str, value: str) -> tuple[str, str]:
    """Keep trailing ``}`` characters that close an outer ``${VAR:-...}`` wrapper out of a matched secret."""
    if not _has_open_env_ref(prefix_text):
        return value, ""
    depth = 0
    for pos, ch in enumerate(value):
        if ch == "{":
            depth += 1
        elif ch == "}":
            if depth == 0:
                return value[:pos], value[pos:]
            depth -= 1
    return value, ""


def _mask_url_secrets(text: str) -> str:
    """Redact literal URL passwords and secret query parameters while keeping pure ``${ENV_VAR}`` references."""
    def mask_val(val: str) -> str:
        return val if _is_pure_env_ref(val) else _redact_secret_value(val)

    def mask_query(match: re.Match[str]) -> str:
        if not is_secret_name(unquote(match.group(2))):
            return match.group(0)
        secret, suffix = _split_trailing_env_braces(text[: match.start()], match.group(3))
        return f"{match.group(1)}{mask_val(secret)}{suffix}"

    text = _URL_PASSWORD.sub(
        lambda m: f"{m.group(1)}{mask_val(m.group(0)[len(m.group(1)):-1])}@",
        text,
    )
    return _QUERY_PARAM.sub(mask_query, text)


def _redact_from_json(value: str, name: str, path: str, redacted: List[str]) -> str:
    """Redact secret fields in a literal ``$from`` JSON map and preserve pure ``${ENV_VAR}`` references."""
    if _is_pure_env_ref(value):
        return value
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        parsed = None
    if isinstance(parsed, dict):
        before = len(redacted)
        sanitized = _redact_config_value(parsed, name, path, redacted)
        return json.dumps(sanitized) if len(redacted) > before else value
    if env_names(value):
        raise ValueError(
            f"Unsupported env fallback in '{path}'; use a plain '${{ENV_VAR}}' for '$from' "
            "and set non-secret defaults as sibling YAML keys."
        )
    return value


def _redact_config_str(value: str, name: str, path: str, redacted: List[str]) -> str:
    """Redact literal secrets, ``${ENV:-default}`` defaults, and URL credentials from a string."""
    if is_secret_entry(name, value):
        if value == "****" or _is_pure_env_ref(value):
            return value
        redacted.append(path)
        return _redact_secret_value(value)
    if "://" in value:
        masked = _mask_url_secrets(value)
        if masked != value:
            redacted.append(path)
        return masked
    return value


def _redact_config_dict(value: dict, path: str, redacted: List[str]) -> dict:
    """Redact entries inside a config mapping, including literal ``$from`` JSON strings."""
    result = {}
    for k, v in value.items():
        key = str(k)
        child_path = f"{path}.{key}" if path else key
        if key == BASE_KEY and isinstance(v, str):
            result[k] = _redact_from_json(v, key, child_path, redacted)
        else:
            result[k] = _redact_config_value(v, key, child_path, redacted)
    return result


def _redact_config_value(value: Any, name: str, path: str, redacted: List[str]) -> Any:
    """Replace literal secret config values and URL credentials with ``****``, keeping ``${ENV_VAR}`` references."""
    if isinstance(value, dict):
        return _redact_config_dict(value, path, redacted)
    if isinstance(value, list):
        return [_redact_config_value(item, name, f"{path}[{i}]", redacted) for i, item in enumerate(value)]
    if isinstance(value, str):
        return _redact_config_str(value, name, path, redacted)
    return value


def generate_test_file(
    folder_path: str,
    framework: str = "pytest",
    output_filename: str | None = None,
    keep_secrets: bool = False,
) -> None:
    """
    Generate a test file from mixed CSV and YAML files in the specified folder.

    Args:
        folder_path (str): Path to the folder containing input files and config.yaml.
        framework (str): Target framework ('pytest' or 'robot').
        output_filename (str): Name of the output file (optional).
        keep_secrets (bool): Retain literal secret values instead of redacting them to ``****``.
    """
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    # Find all files for mixed CSV/YAML support
    all_files = find_all_files(folder_path)

    required = {
        "config.yaml": all_files["config"],
        "test cases file": all_files["test_cases"],
        "modules file": all_files["modules"],
        "elements file": all_files["elements"],
    }
    missing = [label for label, found in required.items() if not found]
    if missing:
        raise ValueError(
            f"Cannot generate: missing {', '.join(missing)} in {folder_path}. "
            "Run `optics init <name>` to scaffold a complete project, or check the path."
        )

    if framework == "pytest":
        generator = PytestGenerator(keep_secrets=keep_secrets)
        default_filename = f"test_{os.path.basename(folder_path)}.py"
    elif framework == "robot":
        generator = RobotGenerator(keep_secrets=keep_secrets)
        default_filename = f"test_{os.path.basename(folder_path)}.robot"
    else:
        raise ValueError(
            f"Unsupported framework: {framework}. Use 'pytest' or 'robot'.")

    # Read and merge data from all files
    test_cases = read_mixed_data(all_files["test_cases"], "test_cases")
    modules = read_mixed_data(all_files["modules"], "modules")
    elements = read_mixed_data(all_files["elements"], "elements")

    # Config is always single YAML file
    config = load_project_yaml(all_files["config"][0]) or {}
    rules = merge_project_popup_rules(parse_popup_rules(config.get("popup_rules") or []), folder_path)
    if rules:
        config["popup_rules"] = [rule.model_dump(mode="json") for rule in rules]

    output_filename = output_filename or default_filename
    generated_folder = str(safe_fs.make_dirs("generated", folder_path))
    code = generator.generate(test_cases, modules, elements, config)
    FileWriter().write(generated_folder, output_filename, code, framework)

    FileWriter().copy_input_templates(folder_path, generated_folder)
