"""A step the runner accepts must also work through the Optics SDK, which ``optics generate`` emits calls to."""
import importlib.util
import inspect
import re

import pytest

from optics_framework.api.keywords import KEYWORD_SOURCES
from optics_framework.common.runner.step_params import public_params
from optics_framework.helper.generate import generate_test_file
from optics_framework.optics import Optics
from tests.units.fakes import optics_over

pytestmark = pytest.mark.white_box

# The runner uses these itself; SDK and Robot users call keywords directly.
NOT_IN_SDK = {"execute_module", "initialise_setup"}

# Defaults that differ on purpose: a new default would change how long a suite that relies on it waits.
SDK_DEFAULT = {
    ("detect_and_press", "timeout"): "10",
    ("assert_presence", "timeout"): "60",
    ("assert_visibility", "timeout"): "60",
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
        param.name: param
        for param in public_params(method)
        if param.name != "self" and param.kind not in (param.VAR_POSITIONAL, param.VAR_KEYWORD)
    }


@pytest.mark.parametrize(("name", "method"), [pytest.param(name, method, id=name) for name, method in sorted(_keywords())])
def test_the_sdk_takes_every_param_the_runner_takes_with_its_default(name, method):
    wrapper = getattr(Optics, name, None)
    assert wrapper is not None, f"Optics has no {name}, so a generated step that calls it fails"
    sdk = _params(wrapper)
    sdk_positional = [n for n, p in sdk.items() if p.kind == p.POSITIONAL_OR_KEYWORD]
    for position, (param_name, param) in enumerate(_params(method).items()):
        assert param_name in sdk, f"Optics.{name} does not take {param_name}"
        if param_name in sdk_positional and (name, param_name) not in SDK_POSITION:
            assert sdk_positional.index(param_name) == position, (
                f"Optics.{name} takes {param_name} by position at {sdk_positional.index(param_name)}, "
                f"the runner at {position}; make it keyword-only"
            )
        if param.default is not param.empty:
            expected = SDK_DEFAULT.get((name, param_name), param.default)
            assert sdk[param_name].default == expected, f"Optics.{name}({param_name}) defaults to {sdk[param_name].default!r}"


@pytest.mark.parametrize(("component", "call", "expected"), [
    pytest.param("app_management", lambda o: o.launch_other_app(bundleid="pkg"), ("launch_other_app", {"app_name": "pkg"}), id="bundleid"),
    pytest.param("verifier", lambda o: o.assert_presence("//a", timeout_str="5"), ("assert_presence", {"timeout": "5"}), id="timeout_str"),
])
def test_an_sdk_call_with_an_old_param_name_still_reaches_the_keyword(component, call, expected):
    recorder = _Recorder()
    call(optics_over(**{component: recorder}))
    keyword, kwargs = expected
    assert {key: recorder.calls[keyword].get(key) for key in kwargs} == kwargs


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
    pytest.param("verifier", "Assert Presence", ["${field}", "timeout_str=5"], {"elements": "//input", "timeout": "5"},
                 id="assert_presence by its old timeout name"),
])
def test_a_generated_step_passes_each_cell_to_the_param_the_runner_binds_it_to(tmp_path, framework, component, keyword, cells, expected):
    recorder = _Recorder()
    optics = optics_over(**{component: recorder})
    path = _generate(tmp_path, keyword, cells, framework)
    (_run_pytest_step if framework == "pytest" else _run_robot_step)(path, optics)
    received = recorder.calls["_".join(keyword.split()).lower()]
    assert {key: received.get(key) for key in expected} == expected, path.read_text()
