import ast
import re
import os
import inspect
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
from optics_framework.common.utils import VarRef, raw_param_indices, substitute_vars, var_refs, whole_var_name
from optics_framework.common.config_handler import (
    BASE_KEY, env_names, is_devices_block, load_project_yaml, mask_env_defaults, sources_of_device,
)
from optics_framework.common.logging_config import is_secret_entry, is_secret_name
from optics_framework.common.runner.data_reader import CSVDataReader, YAMLDataReader, is_elements_header
from optics_framework.common.error import OpticsError
from optics_framework.common.error_detection import ON_SCREEN_ERROR_CASE
from optics_framework.common.models import CaseKind, DeviceStep, parse_popup_rules
from optics_framework.common.utils import split_store_as, walk_project
from optics_framework.helper.case_selection import select_devices
from optics_framework.helper.execute import case_kind, device_problems, load_error_definitions, merge_project_popup_rules

_KWARG = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.DOTALL)
# The texts that the config's bool reads as false.
_OFF = frozenset({"0", "off", "f", "false", "n", "no"})


@lru_cache(maxsize=None)
def _sdk_method(method_name: str) -> Any:
    """The Optics SDK method a generated step calls, or None if unknown."""
    try:
        from optics_framework.optics import Optics  # deferred: pulls in the vision stack
    except ImportError:
        return None
    return getattr(Optics, method_name, None)


@lru_cache(maxsize=None)
def _sdk_parameters(method_name: str) -> Optional[frozenset]:
    """Parameter names of the Optics SDK method a generated step calls, or None if unknown."""
    method = _sdk_method(method_name)
    if method is None:
        return None
    try:
        return frozenset(inspect.signature(method).parameters) - {"self"}
    except (TypeError, ValueError):
        return None


_POSITIONAL = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)


@lru_cache(maxsize=None)
def _runner_keyword(method_name: str) -> Any:
    """The keyword method the runner calls for a step, or None if unknown."""
    try:
        from optics_framework.api.keywords import KEYWORD_SOURCES  # deferred: pulls in the vision stack
    except ImportError:
        return None
    return next((getattr(source, method_name) for source in KEYWORD_SOURCES if hasattr(source, method_name)), None)


@lru_cache(maxsize=None)
def _positional_names(method_name: str) -> Tuple[Tuple[str, ...], Tuple[str, ...]]:
    """The positional parameter names of the runner keyword and of the Optics SDK method a step calls."""
    try:
        from optics_framework.optics import Optics  # deferred: pulls in the vision stack
    except ImportError:
        return (), ()

    def names(method: Any) -> Tuple[str, ...]:
        try:
            parameters = inspect.signature(method).parameters.values()
        except (TypeError, ValueError):
            return ()
        return tuple(p.name for p in parameters if p.name != "self" and p.kind in _POSITIONAL)

    runner = _runner_keyword(method_name)
    sdk = getattr(Optics, method_name, None)
    return (names(runner) if runner else ()), (names(sdk) if sdk else ())


def _positions_to_names(method_name: str, count: int, accepted: Optional[frozenset]) -> Tuple[int, Tuple[str, ...]]:
    """Return where positional runner args diverge from SDK positions (due to keyword-only SDK params) and the names to bind them by."""
    runner, sdk = _positional_names(method_name)
    if accepted is None:
        return count, ()
    for i in range(min(count, len(runner))):
        if runner[i] in accepted and (i >= len(sdk) or sdk[i] != runner[i]):
            rest = runner[i:count]
            return (i, rest) if len(rest) == count - i and all(name in accepted for name in rest) else (count, ())
    return count, ()


def _keyword_argument(param: str, accepted: Optional[frozenset]) -> Optional[Tuple[str, str]]:
    """Split ``name=value`` only when ``name`` is an accepted parameter, leaving locators like ``css=#login`` positional."""
    match = _KWARG.match(param)
    if not match or (accepted is not None and match.group(1) not in accepted):
        return None
    if not match.group(1).isidentifier() or keyword_module.iskeyword(match.group(1)):
        return None
    name, value = match.groups()
    return name, value

_OUTPUT_VARIABLE_PARAMS = {"evaluate": "param1", "date_evaluate": "param1", "read_data": "input_element"}

TestCaseKey = "Test Cases"

_CONFIG_SECTIONS = {
    "driver_sources": [],
    "elements_sources": [],
    "text_detection": [],
    "image_detection": [],
    "popup_rules": [],
    "permissions": {},
}
# Settings the generated file keeps only when the project sets them: the LLM and what hears and speaks to the device.
_KEPT_SETTINGS = ("llm_models", "audio_sources", "speech_to_text", "text_to_speech", "audio_buffer_s", "speech_match", "speech_audio_to_llm")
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

    def check(self, name: str) -> str:
        """A test the generator adds; a project case of the same name keeps its own function."""
        return self._identifier("check", f"test {name}")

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

TestCases = Dict[str, List[str]]
Modules = Dict[str, List[Tuple[str, List[str]]]]
Elements = Dict[str, str | List[str]]
Config = Dict


class TestFrameworkGenerator(ABC):
    def __init__(self, keep_secrets: bool = False):
        self.logger = logging.getLogger(__name__)
        self._by_name: frozenset[str] = frozenset()
        self.keep_secrets = keep_secrets

    @abstractmethod
    def generate(
        self,
        test_cases: TestCases,
        modules: Modules,
        elements: Elements,
        config: Config,
        of_other_devices: frozenset[str] = frozenset(),
        error_definitions: Optional[Dict[str, Dict[str, str]]] = None,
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
        self, params: list[str], elements: Mapping[str, Any], method_name: str, runtime_names: set[str] | None = None,
    ) -> list[_Arg]:
        written = _written_args(params, method_name)
        first_named = next((i for i, arg in enumerate(written) if arg.name is not None), len(written))
        by_name_from, names = _positions_to_names(method_name, first_named, _sdk_parameters(method_name))
        resolved = []
        for i, arg in enumerate(written):
            item = _resolve_argument(arg, i, method_name, elements, runtime_names, self._by_name)
            if by_name_from <= i < first_named:
                item = replace(item, name=names[i - by_name_from], looks_named=False)
            resolved.append(item)
        return resolved


def _stored_names(modules: Modules) -> frozenset[str]:
    """The names the project's steps keep a value under; the SDK fills their ``${name}`` when the step runs."""
    names = (split_store_as(params)[1] for steps in modules.values() for _, params in steps)
    return frozenset(name for name in names if name)


def _devices(config: Config) -> Dict[str, Any]:
    """The devices block of the project's config, or nothing when it has none."""
    block = config.get("devices")
    return block if is_devices_block(block) else {}


def _device_values(config: Config) -> frozenset[str]:
    """The names a device of the config holds as its own value."""
    return frozenset(
        name
        for entry in _devices(config).values()
        if isinstance(entry, dict)
        for name in entry.get("values") or {}
    )


def _read_by_name(modules: Modules, config: Config) -> frozenset[str]:
    """The ``${name}`` params the SDK fills when the step runs: a value a step stores, and a value of a device."""
    return _stored_names(modules) | _device_values(config)


def _written_sections(elements: Elements, config: Config) -> Dict[str, Any]:
    """The copy of ``config``, the project's config.yaml, in the generated pytest file."""
    sections = {key: config.get(key) or empty for key, empty in _CONFIG_SECTIONS.items()}
    sections.update({key: config[key] for key in _KEPT_SETTINGS if config.get(key)})
    devices = _written_devices(elements, config)
    if devices:
        sections["devices"] = devices
    return sections


def _written_devices(elements: Elements, config: Config) -> Dict[str, Any]:
    """Build the generated devices block, copying shared single-value elements into devices that lack them (escaping ``$`` as ``$$`` for env expansion)."""
    devices = _devices(config)
    lacked = {
        name for name in _device_values(config)
        if any(name not in ((entry.get("values") or {}) if isinstance(entry, dict) else {}) for entry in devices.values())
    }
    defaults = {name: values for name, values in _element_values(elements).items() if name in lacked}
    many = sorted(name for name, values in defaults.items() if len(values) > 1)
    if many:
        raise ValueError(
            f"Cannot generate: {', '.join(many)} is a value of a device and an element with more than one value. "
            "A device value is one text, so give the element one value or another name.")
    written = {name: values[0].replace("$", "$$") for name, values in defaults.items()}
    return {
        identifier: {**entry, "values": {**written, **(entry.get("values") or {})}} if written and isinstance(entry, dict) else entry
        for identifier, entry in devices.items()
    }


def _element_values(elements: Elements) -> Dict[str, List[str]]:
    named = {
        name: [str(v) for v in (value if isinstance(value, list) else [value]) if v not in (None, "")]
        for name, value in elements.items()
    }
    return {name: values for name, values in named.items() if values}


def _written_args(params: list[str], method_name: str) -> list[_Arg]:
    accepted = _sdk_parameters(method_name)
    renamed = getattr(_sdk_method(method_name), "_renamed_params", {})
    kwargs = [_keyword_argument(param, accepted) for param in params]
    # In `Enter Text text=Email hello`, `text=Email` is the locator.
    first_named = len(params)
    while first_named and kwargs[first_named - 1]:
        first_named -= 1
    return [
        _Arg(kwarg[1], name=renamed.get(kwarg[0], kwarg[0])) if i >= first_named and kwarg
        else _Arg(param, looks_named=bool(kwarg) and accepted is not None)
        for i, (param, kwarg) in enumerate(zip(params, kwargs))
    ]


def _is_output(arg: _Arg, position: int, method_name: str) -> bool:
    parameter = _OUTPUT_VARIABLE_PARAMS.get(method_name)
    return parameter is not None and (arg.name == parameter or (arg.name is None and position == 0))


def _runtime_names(modules: Modules) -> set[str]:
    names = set()
    for steps in modules.values():
        for keyword, params in steps:
            method = "_".join(keyword.lower().split())
            if keyword not in modules and method in _OUTPUT_VARIABLE_PARAMS:
                names.update(
                    whole_var_name(arg.value) or arg.value.strip()
                    for i, arg in enumerate(_written_args(params, method)) if _is_output(arg, i, method)
                )
    return names


@lru_cache(maxsize=None)
def _fallback_parameters(method_name: str) -> tuple[tuple[str, ...], frozenset[str]]:
    from optics_framework.optics import Optics, _extract_fallback_keys

    method = getattr(Optics, method_name, None)
    if method is None:
        return (), frozenset()
    positional = tuple(name for name in inspect.signature(method).parameters if name != "self")
    return positional, frozenset(_extract_fallback_keys(method))


def _read_in_file(method: str, arg: _Arg, position: int) -> bool:
    """True where the runner fills a ``${name}`` of the step, and neither the SDK method nor the keyword itself does."""
    keyword = _runner_keyword(method)
    sdk = _positional_names(method)[1]
    parameter = arg.name or (sdk[position] if position < len(sdk) else None)
    if keyword is None or parameter is None or parameter in _fallback_parameters(method)[1]:
        return False
    return not getattr(keyword, "_substitutes_own_vars", False) and position not in raw_param_indices(keyword)


def _resolve_argument(
    arg: _Arg, position: int, method: str, elements: Mapping[str, Any], runtime_names: set[str] | None,
    by_name: frozenset[str] = frozenset(),
) -> _Arg:
    """``arg`` as the generated call passes it; a ``${name}`` of ``by_name`` stays as written where the SDK or the keyword fills it."""
    if _is_output(arg, position, method):
        return arg

    runtime_names = runtime_names or set()
    if method == "evaluate":
        _validate_expression(arg.value, elements, runtime_names | by_name)
        return arg

    name = whole_var_name(arg.value)
    if name in runtime_names:
        positional, fallback = _fallback_parameters(method)
        parameter = arg.name or (positional[position] if position < len(positional) else None)
        return _Arg(name, name=arg.name, runtime=True, fallback=parameter in fallback)
    if name in by_name:
        return _Arg(name, name=arg.name, runtime=True) if _read_in_file(method, arg, position) else arg
    if name is None:
        return _resolve_inline_argument(arg, position, method, elements, runtime_names, by_name)
    if name not in elements:
        raise ValueError(f"Element '{name}' not found in elements.")
    return _Arg(name, name=arg.name, element=True)


def _validate_expression(value: str, elements: Mapping[str, Any], runtime_names: set[str]) -> None:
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


def _resolve_inline_argument(
    arg: _Arg, position: int, method: str, elements: Mapping[str, Any], runtime_names: set[str], by_name: frozenset[str],
) -> _Arg:
    if method in {"condition", "read_data"}:
        return arg
    refs = tuple(var_refs(arg.value))
    _validate_refs(refs, elements, runtime_names | by_name)
    read = runtime_names | by_name if _read_in_file(method, arg, position) else runtime_names
    if not any(ref.escaped or ref.name.strip() in read for ref in refs):
        return arg
    return _Arg(arg.value, name=arg.name, inline=_inline_parts(arg.value, refs))


def _validate_refs(refs: Iterable[VarRef], elements: Mapping[str, Any], runtime_names: set[str]) -> None:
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


def _last_case_before_suite_teardown(test_cases: TestCases) -> Optional[str]:
    """The test case that leaves the final screen: the suite teardown may close the app, so a run reads the screen before it."""
    names = list(test_cases)
    if len(names) > 1 and case_kind(str(names[-1])) is CaseKind.SUITE_TEARDOWN:
        names.pop()
    return names[-1] if names else None


def _in_run_order(test_cases: TestCases) -> TestCases:
    """The test cases in the order optics execute runs them: the suite setup first and the suite teardown last."""
    first = [name for name in test_cases if case_kind(str(name)) is CaseKind.SUITE_SETUP]
    last = [name for name in test_cases if case_kind(str(name)) is CaseKind.SUITE_TEARDOWN]
    middle = [name for name in test_cases if name not in first and name not in last]
    return {name: test_cases[name] for name in (*first, *middle, *last)}


def _devices_of_steps(test_cases: TestCases, config: Config) -> List[str]:
    """The devices that the steps name, in the order of config.yaml: a run reads the final screen of each."""
    named = {getattr(step, "device", None) for steps in test_cases.values() for step in steps}
    return [device for device in _devices(config) if device in named]


def _session_data(
    modules: Modules, elements: Elements, config: Config, error_definitions: Optional[Dict[str, Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """Seed variables for runtime expressions, modules that popup rules may call and the on-screen errors to look for."""
    holders = [config, *(entry for entry in _devices(config).values() if isinstance(entry, dict))]
    rules = [rule for holder in holders for rule in holder.get("popup_rules") or []]
    popup_modules = any((rule.get("action") or {}).get("type") == "module" for rule in rules)
    errors = {"error_definitions": error_definitions} if error_definitions else {}
    if not popup_modules and not elements and not errors:
        return {}
    return {
        **errors,
        "modules": {name: [[keyword, list(params)] for keyword, params in steps]
                    for name, steps in modules.items()} if popup_modules else {},
        # The devices block of the generated file holds a device's value, and the SDK adds no element of that name.
        "elements": {name: values for name, values in _element_values(elements).items() if name not in _device_values(config)},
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
_PYTEST_ERROR_SETUP = "    optics.add_error_definitions(SESSION_DATA['error_definitions'])\n"


class PytestGenerator(TestFrameworkGenerator):
    def generate(
        self,
        test_cases: TestCases,
        modules: Modules,
        elements: Elements,
        config: Config,
        of_other_devices: frozenset[str] = frozenset(),
        error_definitions: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> str:
        names = _Identifiers(_PYTEST_RESERVED)
        runtime_names = _runtime_names(modules)
        self._by_name = _read_by_name(modules, config) | of_other_devices
        session = _session_data(modules, elements, config, error_definitions)
        code_parts = [
            _PYTEST_HEADER,
            self._generate_config(elements, config),
            self._generate_elements(elements),
            *([f"SESSION_DATA = {_python_literal(session)}\n"] if session else []),
            _PYTEST_SETUP.format(session=(_PYTEST_SESSION_SETUP if session else "") + (_PYTEST_ERROR_SETUP if error_definitions else "")),
            "# Module functions\n",
        ]
        module_funcs = {name: names.module(name) for name in modules}
        for module_name, steps in modules.items():
            code_parts.append(
                self._generate_module_function(module_funcs[module_name], steps, elements, module_funcs, runtime_names)
            )
        code_parts.append("# Test functions\n")
        devices = _devices(config)
        last = _last_case_before_suite_teardown(test_cases) if error_definitions else None
        for test_case_name, steps in test_cases.items():
            code_parts.append(
                self._generate_test_function(
                    names.test(test_case_name),
                    [(names.module(step), getattr(step, "device", None) if devices else None) for step in steps],
                )
            )
            if test_case_name == last:
                code_parts.append(self._generate_screen_check(names.check(ON_SCREEN_ERROR_CASE), _devices_of_steps(test_cases, config)))
        return "\n".join(code_parts)

    @staticmethod
    def _generate_screen_check(func_name: str, devices: List[str]) -> str:
        """The test that reads the final screen of the suite, once for each device that a step names."""
        if not devices:
            return f"def {func_name}(optics):\n    optics.assert_no_screen_errors()\n"
        return (f"@pytest.mark.parametrize('device', {_python_literal(devices)})\n"
                f"def {func_name}(optics, device):\n    optics.device(device).assert_no_screen_errors()\n")

    def _generate_config(self, elements: Elements, config: Config) -> str:
        sections = _written_sections(elements, self._sanitize_config(config))
        return "\n".join(
            [
                "# Get project path and setup execution output path",
                "PROJECT_PATH = os.path.dirname(os.path.abspath(__file__))",
                "EXECUTION_OUTPUT_PATH = os.environ.get('EXEC_OUTPUT', os.path.join(PROJECT_PATH, 'execution_outputs'))",
                "os.makedirs(EXECUTION_OUTPUT_PATH, exist_ok=True)",
                "",
                "CONFIG = {",
                *(f"    {key!r}: {_python_literal(value)}," for key, value in sections.items()),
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
        self, params: list[str], elements: Elements, method_name: str, runtime_names: set[str] | None = None,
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
        func_name: str,
        steps: List[Tuple[str, List[str]]],
        elements: Elements,
        module_funcs: Mapping[str, str],
        runtime_names: set[str],
    ) -> str:
        lines = [f"def {func_name}(optics: Optics) -> None:"]
        for keyword, params in steps:
            if keyword in module_funcs:
                lines.append(f"    {module_funcs[keyword]}(optics)")
                continue
            method_name = self._method_name(keyword)
            clean_params, store_as = split_store_as(params)
            param_str = ", ".join(self._resolve_params(clean_params, elements, method_name, runtime_names))
            call = f"optics.{method_name}({param_str})"
            lines.append(
                f"    optics.store_element({_python_literal(store_as)}, lambda: {call})" if store_as else f"    {call}"
            )
        return "\n".join(lines) + "\n"

    def _generate_test_function(self, func_name: str, calls: list[tuple[str, Optional[str]]]) -> str:
        """One test function; a module of a step that names a device gets the handle of that device."""
        lines = [f"def {func_name}(optics):"]
        lines.extend(
            f"    {module_func}(optics.device({_python_literal(device)}))" if device else f"    {module_func}(optics)"
            for module_func, device in calls
        )
        return "\n".join(lines) + "\n"


_ROBOT_QUIT = "Quit Optics"


def _screen_check_and_quit(devices: List[str]) -> str:
    """The Robot call that reads the screen of each of ``devices``, or the only one when there are none, then quits."""
    # Qualified, as Evaluate is, since a project module of that name would otherwise take the call.
    check = "optics_framework.optics.Optics.Assert No Screen Errors"
    checks = [f"Use Device    {_robot_cell(device)}    AND    {check}" for device in devices] or [check]
    return "BuiltIn.Run Keywords    " + "    AND    ".join([*checks, _ROBOT_QUIT])


class RobotGenerator(TestFrameworkGenerator):
    def generate(
        self,
        test_cases: TestCases,
        modules: Modules,
        elements: Elements,
        config: Config,
        of_other_devices: frozenset[str] = frozenset(),
        error_definitions: Optional[Dict[str, Dict[str, str]]] = None,
    ) -> str:
        names = _Identifiers()
        self._by_name = _read_by_name(modules, config) | of_other_devices
        keys = {name: names.module(name) for name in elements}
        runtime_names = _runtime_names(modules)
        session = _session_data(modules, elements, config, error_definitions)
        code_parts = [
            self._generate_header(),
            self._generate_variables(elements, keys, config, session),
            self._generate_test_cases(test_cases, config, bool(error_definitions)),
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

    def _transform_config_structure(self, config: Config, elements: Elements) -> Dict[str, Any]:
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
        for key in ("popup_rules", "permissions", *_KEPT_SETTINGS):
            if sanitized.get(key):
                transformed[key] = sanitized[key]
        devices = _written_devices(elements, sanitized)
        if devices:
            transformed["devices"] = devices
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
        config_json = json.dumps(_plain(self._transform_config_structure(config, elements)), separators=(',', ':'))
        lines.extend([f"${{OPTICS_CONFIG_JSON}}=    {_robot_cell(config_json)}", ""])
        if session:
            session_json = json.dumps(_plain(session), separators=(",", ":"))
            lines.extend([f"${{OPTICS_SESSION_JSON}}=    {_robot_cell(session_json)}", ""])
        return "\n".join(lines)

    def _generate_test_cases(self, test_cases: TestCases, config: Config, checks_screen: bool) -> str:
        devices = _devices(config)
        checks = self._screen_checks(test_cases, config) if checks_screen else {}
        lines = ["*** Test Cases ***"]
        for test_case_name, steps in test_cases.items():
            lines.append(_robot_cell(str(test_case_name)))
            lines.append("    [Setup]    Setup Optics")
            in_use = None
            for step in steps:
                device = getattr(step, "device", None) if devices else None
                if device != in_use:
                    lines.append(f"    Use Device    {_robot_cell(device)}")
                    in_use = device
                lines.append(f"    {_robot_cell(str(step))}")
            lines.append(f"    [Teardown]    {checks.get(test_case_name, _ROBOT_QUIT)}")
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _screen_checks(test_cases: TestCases, config: Config) -> dict[str, str]:
        """The teardown of each test that leaves a final screen. Every test opens its own session, so the last screen of a
        device is read in the last test that uses it. Robot runs every keyword of a teardown, also after one that fails."""
        last = _last_case_before_suite_teardown(test_cases)
        devices_by_case: dict[str, list[str]] = {last: []} if last is not None and not _devices(config) else {}
        for device in _devices_of_steps(test_cases, config):
            users = [
                name for name, steps in test_cases.items()
                if case_kind(str(name)) is not CaseKind.SUITE_TEARDOWN and any(step.device == device for step in steps)
            ]
            if users:
                devices_by_case.setdefault(users[-1], []).append(device)
        return {name: _screen_check_and_quit(devices) for name, devices in devices_by_case.items()}

    def _resolve_params(
        self, params: list[str], keys: dict[str, str], method_name: str,
        runtime_names: set[str] | None = None, lines: list[str] | None = None, free_named: bool = False,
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
        self, modules: Modules, keys: dict[str, str], session: Dict[str, Any], runtime_names: set[str],
    ) -> str:
        lines = [
            "*** Keywords ***",
            "Setup Optics",
            "    ${config}=    BuiltIn.Evaluate    optics_framework.common.config_handler.resolve_config_file(json.loads($OPTICS_CONFIG_JSON))    modules=json,optics_framework.common.config_handler",
            "    Set To Dictionary    ${config}    project_path=${EXECDIR}",
            "    Setup    config=${config}",
            *(self._session_setup(session) if session else []),
            "",
            _ROBOT_QUIT,
            "    Quit",
            "",
        ]
        for module_name, steps in modules.items():
            lines.append(_robot_cell(str(module_name)))
            for keyword, params in steps:
                method = self._method_name(keyword)
                name = " ".join(keyword.split())
                if method == "evaluate" and keyword not in modules:
                    # Robot also has a built-in Evaluate with a different signature.
                    name = "optics_framework.optics.Optics.Evaluate"
                clean_params, store_as = split_store_as(params)
                # The runner keeps nothing from a step that runs a module, so neither does the suite.
                store_as = None if keyword in modules else store_as
                args = self._resolve_params(clean_params, keys, method, runtime_names, lines, free_named=bool(store_as))
                if store_as:
                    # Robot cannot pass Store Element a call, and a "${var}=" assignment logs the value before it is
                    # stored as a secret; Run And Store stores it first and returns nothing. Qualified, as Evaluate is,
                    # since a project module named Run And Store would otherwise take the call.
                    cells = ["optics_framework.optics.Optics.Run And Store", _robot_cell(" ".join(keyword.split())), *args,
                             f"store_as={_robot_cell(store_as)}"]
                else:
                    cells = [_robot_cell(name), *args]
                lines.append("    " + "    ".join(cells))
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _session_setup(session: Dict[str, Any]) -> List[str]:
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
            *(["    optics_framework.optics.Optics.Add Error Definitions    ${session_data}[error_definitions]"] if "error_definitions" in session else []),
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
            "tnz>=0.6.8,<0.7",
            "ebcdic",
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
        if {"error_code", "match_string"}.issubset(headers):
            return "csv", "error_definitions"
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


def _iter_project_files(folder_path: str) -> Iterator[Tuple[str, str, str]]:
    """Yield ``(file_path, file_format, content_type)`` recursively under ``folder_path``, skipping caches and generated artifacts."""
    for root, _dirs, files in walk_project(folder_path):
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
        "error_definitions": [],
        "config": [],
    }
    # In walk order whatever the format, as optics execute reads them; a config is YAML only.
    for file_path, file_format, content_type in _iter_project_files(folder_path):
        if content_type in files and (content_type != "config" or file_format == "yaml"):
            files[content_type].append(file_path)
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
    conflict_sources = {}

    for file_path in files:
        data = _read_project_file(file_path, data_type)
        for key, value in data.items():
            if key in merged_data:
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


def _block_problems(config: Config) -> List[str]:
    """Why code cannot be generated for the devices block of the project, when it cannot."""
    devices = _devices(config)
    if BASE_KEY in devices:
        # The generated file holds each device's values, and $from gives the devices only when a run starts.
        return [f"config.yaml takes its devices from {BASE_KEY}. Write the devices out in config.yaml to generate code."]
    invalid = [name for name, entry in devices.items() if not isinstance(entry, dict) or not entry.get("driver_sources")]
    if invalid:
        return [f"devices.{name} in config.yaml must be a mapping with driver_sources." for name in invalid]
    return []


def _is_on(details: Any) -> bool:
    """Whether a driver entry of config.yaml is enabled, as the config reads it: a quoted ``"false"`` is off."""
    enabled = details.get("enabled") if isinstance(details, dict) else None
    return bool(enabled) and str(enabled).strip().lower() not in _OFF


def _put_on_device(test_cases: TestCases, config: Config, on: List[str]) -> tuple[TestCases, Config]:
    """The project as ``optics execute --on`` runs it on one device: each step on it, and the SDK opens no other entry."""
    devices = _devices(config)
    if not devices:
        raise ValueError("Cannot generate: --on names a device of the devices block in config.yaml, and it has no such block.")
    if any(getattr(step, "device", None) for steps in test_cases.values() for step in steps):
        raise ValueError("Cannot generate: the steps name their devices, so --on has no step to give a device.")
    try:
        selected = select_devices(list(devices), on)
    except OpticsError as error:
        raise ValueError(f"Cannot generate: {error.message}") from error
    if len(selected) > 1:
        raise ValueError(f"Cannot generate: the generated code runs on one device, and --on names {', '.join(selected)}. "
                         "Generate once for each device, each with its own --output.")
    device = selected[0]
    if devices[device].get("lease"):
        raise ValueError(f"Cannot generate: devices.{device} leases its devices, and only optics execute --on leases one.")
    steps_on_device = {case: [DeviceStep(step, device) for step in steps] for case, steps in test_cases.items()}
    on_device = {**config, "devices": {device: devices[device]}}
    if config.get("elements_sources") or config.get("audio_sources"):
        # With one entry left, the SDK cannot tell which shared source is for a driver of the entries taken out.
        drivers = {name: {driver for source in entry["driver_sources"] for driver, details in source.items() if _is_on(details)}
                   for name, entry in devices.items()}
        for kind in ("elements_sources", "audio_sources"):
            if config.get(kind):
                on_device[kind] = sources_of_device(config[kind], drivers, device)
    return steps_on_device, on_device


def _for_devices(test_cases: TestCases, config: Config, on: List[str] | None) -> tuple[TestCases, Config]:
    """The steps and the config that the code is generated for; a ValueError says why it cannot be."""
    problems = _block_problems(config)
    if on and not problems:
        test_cases, config = _put_on_device(test_cases, config, on)
    problems = problems or device_problems(test_cases, _devices(config))
    if problems:
        raise ValueError("Cannot generate: " + " ".join(problems))
    return test_cases, config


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
    on: List[str] | None = None,
) -> None:
    """Generate a ``'pytest'`` or ``'robot'`` test file from a project's CSV/YAML files.

    Set ``keep_secrets=True`` to retain literal secret values instead of redacting them to ``****``.
    ``on`` selects the single device from the ``devices`` block for a suite whose steps name no device.
    """
    logging.basicConfig(level=logging.INFO, format="%(message)s")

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

    test_cases = read_mixed_data(all_files["test_cases"], "test_cases")
    modules = read_mixed_data(all_files["modules"], "modules")
    elements = read_mixed_data(all_files["elements"], "elements")

    config = load_project_yaml(all_files["config"][0]) or {}
    # A value of a device that --on leaves out stays a ${name}, as optics execute --on leaves it until its step runs.
    of_other_devices = _device_values(config) - frozenset(elements)
    test_cases, config = _for_devices(test_cases, config, on)
    test_cases = _in_run_order(test_cases)
    rules = merge_project_popup_rules(parse_popup_rules(config.get("popup_rules") or []), folder_path)
    if rules:
        config["popup_rules"] = [rule.model_dump(mode="json") for rule in rules]

    output_filename = output_filename or default_filename
    generated_folder = str(safe_fs.make_dirs("generated", folder_path))
    error_definitions = load_error_definitions(all_files["error_definitions"]).get_all()
    code = generator.generate(test_cases, modules, elements, config, of_other_devices, error_definitions)
    FileWriter().write(generated_folder, output_filename, code, framework)

    FileWriter().copy_input_templates(folder_path, generated_folder)
