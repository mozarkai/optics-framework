"""A step the runner accepts must also work through the Optics SDK, which ``optics generate`` emits calls to."""
import ast
import importlib.util
import inspect
import pathlib
import re

import pytest

from optics_framework.api.keywords import KEYWORD_SOURCES
from optics_framework.helper.generate import generate_test_file
from optics_framework.optics import Optics

pytestmark = pytest.mark.white_box

# The runner uses these itself; SDK and Robot users call keywords directly.
NOT_IN_SDK = {"execute_module", "initialise_setup"}

# Where the SDK names a param differently, the name it takes instead. Tracked in #484.
SDK_NAME = {
    ("invoke_api", "api_identifier"): "api",
    ("launch_other_app", "app_name"): "bundleid",
    ("read_data", "input_element"): "element",
    ("read_data", "file_path"): "source",
    ("assert_presence", "timeout_str"): "timeout",
    ("assert_visibility", "timeout_str"): "timeout",
}

# Defaults that differ on purpose or still wait for a decision in #484.
SDK_DEFAULT = {
    ("detect_and_press", "timeout"): "10",
    ("assert_presence", "timeout_str"): "60",
    ("assert_visibility", "timeout_str"): "60",
}


# SDK callers already pass event_name third here, so it stays there; `optics generate` names every value from that position on.
SDK_POSITION = {
    ("enter_text", "event_name"),
    ("enter_number", "event_name"),
    ("clear_element_text", "event_name"),
    ("scroll_from_element", "event_name"),
    ("swipe_from_element", "event_name"),
}


def _keywords():
    for source in KEYWORD_SOURCES:
        for name, method in inspect.getmembers(source, inspect.isfunction):
            if not name.startswith(("_", "test")) and name not in NOT_IN_SDK:
                yield name, method


def _params(method):
    return {
        name: param
        for name, param in inspect.signature(method).parameters.items()
        if name != "self" and param.kind not in (param.VAR_POSITIONAL, param.VAR_KEYWORD)
    }


@pytest.mark.parametrize(("name", "method"), [pytest.param(name, method, id=name) for name, method in sorted(_keywords())])
def test_the_sdk_takes_every_param_the_runner_takes_with_its_default(name, method):
    wrapper = getattr(Optics, name, None)
    assert wrapper is not None, f"Optics has no {name}, so a generated step that calls it fails"
    sdk = _params(wrapper)
    sdk_positional = [n for n, p in sdk.items() if p.kind == p.POSITIONAL_OR_KEYWORD]
    for position, (param_name, param) in enumerate(_params(method).items()):
        sdk_name = SDK_NAME.get((name, param_name), param_name)
        assert sdk_name in sdk, f"Optics.{name} does not take {sdk_name}"
        if sdk_name in sdk_positional and (name, param_name) not in SDK_POSITION:
            assert sdk_positional.index(sdk_name) == position, (
                f"Optics.{name} takes {sdk_name} by position at {sdk_positional.index(sdk_name)}, "
                f"the runner at {position}; make it keyword-only"
            )
        if param.default is not param.empty:
            expected = SDK_DEFAULT.get((name, param_name), param.default)
            assert sdk[sdk_name].default == expected, f"Optics.{name}({sdk_name}) defaults to {sdk[sdk_name].default!r}"


class _Recorder:
    """Stands in for an API object and keeps the keyword arguments each keyword call got."""

    def __init__(self):
        self.calls = {}

    def __getattr__(self, name):
        def record(*_args, **kwargs):
            self.calls[name] = kwargs
        return record


ELEMENTS = "Element_Name,Element_ID\nfield,//input\nleft,10\ntop,20\n"
CONFIG = (
    "driver_sources:\n  - appium:\n      enabled: true\n      url: http://localhost:4723\n"
    "elements_sources:\n  - appium_find_element:\n      enabled: true\n"
)
AOI = {"aoi_x": "10", "aoi_y": "20", "aoi_width": "30", "aoi_height": "40"}


def _generate(tmp_path, keyword, cells, framework):
    columns = ",".join(f"param_{i}" for i in range(1, len(cells) + 1))
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nT,M\n")
    (tmp_path / "modules.csv").write_text(f"module_name,module_step,{columns}\nM,{keyword},{','.join(cells)}\n")
    (tmp_path / "elements.csv").write_text(ELEMENTS)
    (tmp_path / "config.yaml").write_text(CONFIG)
    generate_test_file(str(tmp_path), framework=framework)
    return tmp_path / "generated" / "Tests" / f"test_{tmp_path.name}.{'py' if framework == 'pytest' else 'robot'}"


def _run_pytest_step(path, optics):
    spec = importlib.util.spec_from_file_location("generated_step", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.m(optics)


def _run_robot_step(path, optics):
    """Calls the step's keyword as Robot would: values before the first name=value by position, the rest by name."""
    lines = path.read_text().splitlines()
    elements = dict(re.findall(r"^\.\.\.\s+(\w+)=(.*)$", path.read_text(), re.M))
    keyword, *cells = re.split(r" {4}", lines[lines.index("M") + 1].strip())

    def value(cell):
        return re.sub(r"\$\{ELEMENTS\}\[(\w+)\]", lambda m: elements[m.group(1)], cell)

    args = [value(cell) for cell in cells if not re.match(r"^\w+=", cell)]
    kwargs = dict((key, value(rest)) for key, rest in (cell.split("=", 1) for cell in cells if re.match(r"^\w+=", cell)))
    getattr(optics, "_".join(keyword.split()).lower())(*args, **kwargs)


@pytest.mark.parametrize("framework", ["pytest", "robot"])
@pytest.mark.parametrize(("component", "keyword", "cells", "expected"), [
    pytest.param("action_keyword", "Enter Text", ["${field}", "hi", "${left}", "20", "30", "40", "ev", "2"],
                 {"element": "//input", **AOI, "event_name": "ev", "index": "2"}, id="enter_text"),
    pytest.param("action_keyword", "Enter Number", ["${field}", "5", "10", "20", "30", "40"], AOI, id="enter_number"),
    pytest.param("action_keyword", "Clear Element Text", ["${field}", "10", "${top}", "30", "40", "ev"],
                 {**AOI, "event_name": "ev"}, id="clear_element_text"),
    pytest.param("action_keyword", "Scroll From Element", ["${field}", "up", "50", "10", "20", "30", "40"],
                 {"scroll_length": "50", **AOI}, id="scroll_from_element"),
    pytest.param("action_keyword", "Swipe From Element", ["${field}", "left", "50", "${left}", "20", "30", "40", "ev"],
                 {"swipe_length": "50", **AOI, "event_name": "ev"}, id="swipe_from_element"),
    pytest.param("action_keyword", "Enter Text", ["${field}", "hi"], {"text": "hi", "aoi_x": "0", "event_name": None}, id="enter_text without AOI"),
    pytest.param("action_keyword", "Get Text", ["${field}", "1", "10", "${top}", "30", "40"], {**AOI, "index": "1"}, id="get_text"),
    pytest.param("app_management", "Launch Other App", ["pkg", "ev"], {"app_name": "pkg", "event_name": "ev"}, id="launch_other_app"),
])
def test_a_generated_step_passes_each_cell_to_the_param_the_runner_binds_it_to(tmp_path, framework, component, keyword, cells, expected):
    optics = Optics()
    recorder = _Recorder()
    setattr(optics, component, recorder)
    path = _generate(tmp_path, keyword, cells, framework)
    (_run_pytest_step if framework == "pytest" else _run_robot_step)(path, optics)
    received = recorder.calls["_".join(keyword.split()).lower()]
    assert {key: received.get(key) for key in expected} == expected, path.read_text()


_STUB_PATH = pathlib.Path(__file__).resolve().parents[2] / "optics_framework" / "optics.pyi"
_DUNDER = frozenset({"__init__", "__enter__", "__exit__"})


def _stub_methods() -> dict[str, tuple[list[tuple[str, str, bool, object]], ...]]:
    tree = ast.parse(_STUB_PATH.read_text(encoding="utf-8"), str(_STUB_PATH))
    optics_cls = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Optics"
    )
    methods: dict[str, list[tuple[str, str, bool, object]]] = {}
    for node in optics_cls.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        pos = [a for a in node.args.posonlyargs + node.args.args if a.arg != "self"]
        pos_defaults = [None] * (len(pos) - len(node.args.defaults)) + list(node.args.defaults)
        params: list[tuple[str, str, bool, object]] = [
            (arg.arg, "POS", d is not None, ast.literal_eval(d) if d is not None else None)
            for arg, d in zip(pos, pos_defaults)
        ]
        if node.args.vararg is not None:
            params.append((node.args.vararg.arg, "VAR_POS", False, None))
        for arg, d in zip(node.args.kwonlyargs, node.args.kw_defaults):
            params.append((arg.arg, "KW_ONLY", d is not None, ast.literal_eval(d) if d is not None else None))
        methods[node.name] = params
    return methods


def _runtime_params(func) -> list[tuple[str, str, bool, object]]:
    out: list[tuple[str, str, bool, object]] = []
    for p in inspect.signature(func).parameters.values():
        if p.name == "self":
            continue
        kind = {
            p.POSITIONAL_ONLY: "POS",
            p.POSITIONAL_OR_KEYWORD: "POS",
            p.VAR_POSITIONAL: "VAR_POS",
            p.KEYWORD_ONLY: "KW_ONLY",
        }[p.kind]
        has_default = p.default is not p.empty
        out.append((p.name, kind, has_default, p.default if has_default else None))
    return out


def test_optics_stub_matches_runtime_signatures():
    stub = _stub_methods()
    runtime = {
        name: _runtime_params(getattr(Optics, name))
        for name in ("__init__", *sorted(n for n in dir(Optics) if not n.startswith("_")), "__enter__", "__exit__")
        if callable(inspect.getattr_static(Optics, name, None))
        and (not name.startswith("_") or name in _DUNDER)
    }
    assert set(stub) == set(runtime), "Run: python scripts/generate_optics_stub.py"
    mismatches = {
        name: (stub[name], runtime[name])
        for name in runtime
        if stub[name] != runtime[name]
    }
    assert not mismatches, f"optics.pyi out of date (run scripts/generate_optics_stub.py): {mismatches}"
