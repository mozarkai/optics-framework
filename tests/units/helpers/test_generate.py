from __future__ import annotations

import importlib.util
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from optics_framework.common.base_factory import InstanceFallback
from optics_framework.common.error import OpticsError
from optics_framework.common.factories import DeviceFactory, ElementSourceFactory
from optics_framework.common.runner.data_reader import YAMLDataReader
from optics_framework.helper.generate import (
    PytestGenerator,
    RobotGenerator,
    generate_test_file,
)
from optics_framework.optics import Optics
from tests.units.fakes import Phone, PhoneDriver, PhoneSource

pytestmark = pytest.mark.generate


CSV_TEST_CASES = """\
test_case,test_step
Login Test,Login Module
Login Test,Verify Module
"""

CSV_MODULES = """\
module_name,module_step,param_1,param_2
Login Module,Launch App,,
Login Module,Enter Text,${username_field},testuser
Login Module,Sleep,3000,
Verify Module,Validate Element,${login_button},
"""

CSV_ELEMENTS = """\
Element_Name,Element_ID
username_field,//input[@id='user']
login_button,loginBtn
"""

YAML_TEST_CASES = """\
Test Cases:
  - Login Test:
      - Login Module
      - Verify Module
"""

YAML_MODULES = """\
Modules:
  - Login Module:
      - Launch App
      - Enter Text ${username_field} testuser
      - Sleep 3000
  - Verify Module:
      - Validate Element ${login_button}
"""

YAML_ELEMENTS = """\
Elements:
  username_field: "//input[@id='user']"
  login_button: loginBtn
"""

CONFIG_YAML = """\
driver_sources:
  - appium:
      enabled: true
      url: http://localhost:4723
      capabilities:
        platformName: Android
elements_sources:
  - appium_find_element:
      enabled: true
"""


def _write(folder: Path, name: str, content: str) -> Path:
    path = folder / name
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def csv_project(tmp_path: Path) -> Path:
    _write(tmp_path, "test_cases.csv", CSV_TEST_CASES)
    _write(tmp_path, "modules.csv", CSV_MODULES)
    _write(tmp_path, "elements.csv", CSV_ELEMENTS)
    _write(tmp_path, "config.yaml", CONFIG_YAML)
    return tmp_path


@pytest.fixture
def yaml_project(tmp_path: Path) -> Path:
    _write(tmp_path, "test_cases.yaml", YAML_TEST_CASES)
    _write(tmp_path, "modules.yaml", YAML_MODULES)
    _write(tmp_path, "elements.yaml", YAML_ELEMENTS)
    _write(tmp_path, "config.yaml", CONFIG_YAML)
    return tmp_path


class TestYAMLDataReader:

    def test_read_modules_dict_form(self, tmp_path):
        # Modules can also be a mapping (not a list of single-key dicts).
        _write(tmp_path, "m.yaml", "Modules:\n  Login Module:\n    - Sleep 1\n")
        modules = YAMLDataReader().read_modules(str(tmp_path / "m.yaml"))
        assert modules == {"Login Module": [("Sleep", ["1"])]}


def _resolve(framework, params, elements, method_name):
    if framework == "pytest":
        return PytestGenerator()._resolve_params(params, elements, method_name)
    return RobotGenerator()._resolve_params(params, {name: name for name in elements}, method_name)


class TestResolveParams:


    def test_unknown_method_keeps_name_value_as_kwarg(self):
        assert _resolve("pytest", ["mode=fast"], {}, "custom_widget_tap") == ["mode='fast'"]


def _generated_output(folder: Path, framework: str) -> str:
    ext = "py" if framework == "pytest" else "robot"
    out = folder / "generated" / "Tests" / f"test_{folder.name}.{ext}"
    assert out.exists(), f"expected generated file at {out}"
    return out.read_text(encoding="utf-8")


def _robot_sections(code: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    section = ""
    entry = ""
    for raw in code.splitlines():
        line = raw.rstrip()
        if not line:
            continue
        if line.startswith("*** ") and line.endswith(" ***"):
            section = line
            sections[section] = {}
            entry = ""
        elif not line.startswith((" ", "\t")):
            entry = line
            sections.setdefault(section, {})[entry] = []
        elif section and entry:
            sections[section][entry].append(line.strip())
    return sections


def _load_generated_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestGenerateTestFile:
    @pytest.mark.parametrize("framework", ["pytest", "robot"])
    def test_literal_module_calls_run_the_named_child(self, csv_project, framework):
        pytest.importorskip("appium")
        if framework == "robot":
            pytest.importorskip("robot")
        _write(csv_project, "test_cases.csv", "test_case,test_step\nPassing,Parent\nFailing,Other Parent\n")
        _write(csv_project, "modules.csv", """\
module_name,module_step,param_1,param_2
Parent,Execute Module,Middle
Middle,Execute Module,Check Total
Other Parent,execute_module,Check_Total
Check Total,Assert Equality,paid,paid
Check_Total,Assert Equality,pending,paid
""")
        filename = "test_checkout.py" if framework == "pytest" else "checkout.robot"
        generate_test_file(str(csv_project), framework, filename)
        suite = csv_project / "generated" / "Tests" / filename
        if framework == "pytest":
            args = ["pytest", "-q", "--junitxml=results.xml"]
        else:
            args = ["robot", "--xunit", "results.xml"]
        run = subprocess.run([sys.executable, "-m", *args, str(suite)], cwd=csv_project,
                             capture_output=True, text=True, timeout=60)
        assert run.returncode == 1, run.stdout + run.stderr
        cases = {case.get("name").removeprefix("test_").casefold(): case
                 for case in ET.parse(csv_project / "results.xml").iter("testcase")}
        assert set(cases) == {"passing", "failing"}
        for tag in ("failure", "error", "skipped"):
            assert cases["passing"].find(tag) is None, run.stdout + run.stderr
        for tag in ("error", "skipped"):
            assert cases["failing"].find(tag) is None, run.stdout + run.stderr
        failure = cases["failing"].find("failure")
        assert failure is not None, run.stdout
        assert "Expected 'paid', got 'pending'" in failure.get("message", ""), run.stdout

    def test_pytest_executes_nested_colliding_and_named_execute_module_calls(self, csv_project, monkeypatch):
        phone = Phone([])
        driver = PhoneDriver(phone)
        monkeypatch.setattr(DeviceFactory, "get_driver", lambda *_args, **_kw: InstanceFallback([driver]))
        monkeypatch.setattr(
            ElementSourceFactory,
            "get_driver",
            lambda *_args, **_kw: InstanceFallback([PhoneSource(phone, driver)]),
        )
        _write(
            csv_project,
            "test_cases.csv",
            "test_case,test_step\nPassing,Parent\nFailing,Other Parent\nEscaped,Escaped Parent\n",
        )
        _write(
            csv_project,
            "modules.csv",
            """\
module_name,module_step,param_1,param_2
Parent,Execute Module,Middle
Parent,Direct Child,unused_param
Parent,Sleep,0
Middle,Execute Module,module_name = Check Total
Other Parent,execute_module,module_name=Check_Total
Escaped Parent,Execute Module,$${var_mod}
Direct Child,Assert Equality,yes,yes
Sleep,Assert Equality,should_not_run,unused
Check Total,Assert Equality,paid,paid
Check_Total,Assert Equality,pending,paid
${var_mod},Assert Equality,ok,ok
""",
        )
        generate_test_file(str(csv_project), "pytest", "test_nested.py")
        generated_code = (csv_project / "generated" / "Tests" / "test_nested.py").read_text(encoding="utf-8")
        assert "direct_child(optics)" in generated_code
        assert "optics.sleep('0')" in generated_code
        suite = _load_generated_module(csv_project / "generated" / "Tests" / "test_nested.py", "gen_test_nested")
        optics = Optics()
        optics.setup(config=suite.CONFIG)
        try:
            suite.test_passing(optics)
            suite.test_escaped(optics)
            with pytest.raises(OpticsError, match=r"Expected 'paid', got 'pending'"):
                suite.test_failing(optics)
        finally:
            optics.quit()

    def test_robot_export_resolves_nested_calls_and_keyword_collisions(self, csv_project):
        _write(
            csv_project,
            "test_cases.csv",
            "test_case,test_step\nPassing,Parent\nFailing,Other Parent\nReserved,Setup\n",
        )
        _write(
            csv_project,
            "modules.csv",
            """\
module_name,module_step,param_1,param_2
Parent,Execute Module,Middle
Parent,Direct Child,unused_param
Middle,Execute Module,module_name = Check Total
Other Parent,execute_module,module_name=Check_Total
Setup,Execute Module,Sleep
Setup,Sleep,1
Direct Child,Assert Equality,yes,yes
Sleep,Assert Equality,ok,ok
Check Total,Assert Equality,paid,paid
Check_Total,Assert Equality,pending,paid
""",
        )
        generate_test_file(str(csv_project), "robot", "checkout.robot")
        sections = _robot_sections((csv_project / "generated" / "Tests" / "checkout.robot").read_text(encoding="utf-8"))
        tests = sections["*** Test Cases ***"]
        keywords = sections["*** Keywords ***"]
        assert tests["Reserved"] == ["[Setup]    Setup Optics", "Setup 2", "[Teardown]    Quit Optics"]
        assert keywords["Parent"] == ["Middle", "Direct Child"]
        assert keywords["Middle"] == ["Check Total"]
        assert keywords["Other Parent"] == ["Check_Total 2"]
        assert keywords["Setup 2"] == ["Sleep 2", "Sleep    1"]
        assert keywords["Sleep 2"] == ["Assert Equality    ok    ok"]
        assert keywords["Check Total"] == ["Assert Equality    paid    paid"]
        assert keywords["Check_Total 2"] == ["Assert Equality    pending    paid"]

    @pytest.mark.parametrize("framework", ["pytest", "robot"])
    def test_yaml_cross_file_and_quoted_execute_module_calls(self, tmp_path, framework):
        _write(tmp_path, "config.yaml", CONFIG_YAML)
        _write(tmp_path, "elements.yaml", YAML_ELEMENTS)
        _write(tmp_path, "test_cases.yaml", "Test Cases:\n  Flow:\n    - Parent\n")
        _write(
            tmp_path,
            "modules_parent.yaml",
            """\
Modules:
  Parent:
    - Execute Module "Check Total"
    - Execute Module module_name="Check_Total"
    - Sleep Well
""",
        )
        _write(
            tmp_path,
            "modules_child.yaml",
            """\
Modules:
  Check Total:
    - Assert Equality paid paid
  Check_Total:
    - Assert Equality pending paid
  Sleep Well:
    - Assert Equality ok ok
""",
        )
        filename = "test_yaml_mod.py" if framework == "pytest" else "yaml_mod.robot"
        generate_test_file(str(tmp_path), framework, filename)
        code = (tmp_path / "generated" / "Tests" / filename).read_text(encoding="utf-8")
        if framework == "pytest":
            assert "check_total(optics)" in code
            assert "check_total_2(optics)" in code
            assert "sleep_well(optics)" in code
        else:
            keywords = _robot_sections(code)["*** Keywords ***"]
            assert keywords["Parent"] == ["Check Total", "Check_Total 2", "Sleep Well"]

    @pytest.mark.parametrize("framework", ["pytest", "robot"])
    @pytest.mark.parametrize(("arguments", "reason"), [
        ("Missing", "Missing"),
        ("module_name=Missing", "Missing"),
        ("${username_field}", "literal"),
        ("module_name=${username_field}", "literal"),
        ("prefix_${username_field}", "literal"),
        ("", "one"),
        ("module_name=", "one"),
        ("Login Module,extra", "one"),
    ])
    def test_unsupported_module_call_explains_the_target(self, csv_project, framework, arguments, reason):
        _write(csv_project, "modules.csv",
               f"module_name,module_step,param_1,param_2\nLogin Module,Execute Module,{arguments}\n")
        project = str(csv_project)
        with pytest.raises(ValueError, match=rf"Execute Module.*{reason}"):
            generate_test_file(project, framework)

    @pytest.mark.parametrize("framework", ["pytest", "robot"])
    def test_pipeline_from_yaml(self, yaml_project, framework):
        generate_test_file(str(yaml_project), framework=framework)
        code = _generated_output(yaml_project, framework)
        assert "Verify Module" in code or "verify_module" in code


    def test_copies_input_templates(self, csv_project):
        templates = csv_project / "input_templates"
        templates.mkdir()
        (templates / "logo.png").write_bytes(b"fake-png")
        generate_test_file(str(csv_project), framework="pytest")
        copied = csv_project / "generated" / "Tests" / "input_templates" / "logo.png"
        assert copied.exists()
        assert copied.read_bytes() == b"fake-png"
