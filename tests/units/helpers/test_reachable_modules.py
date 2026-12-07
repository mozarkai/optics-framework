"""Tests for pre-flight reachable-module checks in ``device_pool`` and ``execute``."""
import csv
from pathlib import Path

import pytest

from optics_framework.helper.device_pool import _Project
from optics_framework.helper.execute import BaseRunner, RunnerArgs


_POOL_CONFIG = """\
driver_sources:
  - appium:
      enabled: false
devices:
  PH1:
    driver_sources:
      - playwright: {enabled: true}
  PH2:
    driver_sources:
      - playwright: {enabled: true}
"""

_DRIVERLESS_CONFIG = """\
driver_sources:
  - selenium:
      enabled: false
elements_sources: []
"""


def _write_csv(path: Path, headers: list[str], rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(headers)
        writer.writerows(rows)


def _pool_project(
    tmp_path: Path,
    cases: list[list[str]],
    modules: list[list[str]],
    elements: list[list[str]] | None = None,
    include: list[str] | None = None,
) -> _Project:
    (tmp_path / "config.yaml").write_text(_POOL_CONFIG, encoding="utf-8")
    _write_csv(tmp_path / "cases.csv", ["test_case", "test_step"], cases)
    _write_csv(
        tmp_path / "modules.csv",
        ["module_name", "module_step", "param_1", "param_2", "param_3", "param_4"],
        modules,
    )
    if elements is not None:
        _write_csv(tmp_path / "elements.csv", ["Element_Name", "Element_ID"], elements)
    _write_csv(tmp_path / "apis.csv", ["api_name", "url", "method"], [["my_api", "https://example.com", "GET"]])
    return _Project(RunnerArgs(folder_path=str(tmp_path), include=include, repeat=2), on=["PH1", "PH2"])


def _driverless_project(
    tmp_path: Path,
    cases: list[list[str]],
    modules: list[list[str]],
    elements: list[list[str]] | None = None,
    include: list[str] | None = None,
) -> BaseRunner:
    (tmp_path / "config.yaml").write_text(_DRIVERLESS_CONFIG, encoding="utf-8")
    _write_csv(tmp_path / "cases.csv", ["test_case", "test_step"], cases)
    _write_csv(
        tmp_path / "modules.csv",
        ["module_name", "module_step", "param_1", "param_2", "param_3", "param_4"],
        modules,
    )
    if elements is not None:
        _write_csv(tmp_path / "elements.csv", ["Element_Name", "Element_ID"], elements)
    _write_csv(tmp_path / "apis.csv", ["api_name", "url", "method"], [["my_api", "https://example.com", "GET"]])
    return BaseRunner(RunnerArgs(folder_path=str(tmp_path), include=include, opens_devices=False))


@pytest.mark.parametrize(
    "step_row",
    [
        ["Fast", "Invoke API", "my_api", "event_name=Audit", "", ""],
        ["Fast", "Enter Text", "#box", "Audit", "", ""],
        ["Fast", "Run Loop", "Body", "${item}", "Audit", ""],
        ["Fast", "Condition", "${mode}=Audit", "Body", "", ""],
        ["Fast", "Sleep", "0", "", "", ""],
    ],
    ids=["named-event-param", "positional-text-param", "loop-iteration-value", "condition-eq-expr", "builtin-keyword-collision"],
)
def test_pool_repeat_ignores_unrelated_params_matching_meeting_modules(tmp_path: Path, step_row: list[str]) -> None:
    modules = [
        step_row,
        ["Body", "Log", "ok", "", "", ""],
        ["Audit", "Wait For Devices", "sync", "5", "", ""],
        ["Sleep", "Check Across Devices", "${v}", "same", "", ""],
    ]
    cases = [["FastCase", "Fast"], ["AdminCase", "Audit"], ["SleepCase", "Sleep"]]
    project = _pool_project(tmp_path, cases, modules, include=["FastCase"])
    assert project._uses_device_meeting() is False


@pytest.mark.parametrize(
    ("entry_steps", "elements"),
    [
        ([["Fast", "Audit", "", "", "", ""]], None),
        ([["Fast", "Execute Module", "module_name=Audit", "", "", ""]], None),
        ([["Fast", "Execute Module", "${next_mod}", "", "", ""]], [["next_mod", "Audit"]]),
        ([["Fast", "Execute Module", "${call}", "", "", ""]], [["call", "module_name=Audit"]]),
        ([["Fast", "Execute Module", "module_name=${next_mod}", "", "", ""]], [["next_mod", "Body"], ["next_mod", "Audit"]]),
        ([["Fast", "Run Loop", "Audit", "2", "", ""]], None),
        ([["Fast", "Run Loop", "target=Audit", "", "", ""]], None),
        ([["Fast", "Condition", "!Audit", "Body", "", ""]], None),
        ([["Fast", "Condition", "${ok}", "Body", "Audit", ""]], None),
    ],
    ids=[
        "nested-module-step",
        "execute-module-named-arg",
        "execute-module-element-var",
        "execute-module-element-named-kwarg",
        "execute-module-named-element-fallback",
        "run-loop-target",
        "run-loop-named-target",
        "condition-negated-module-check",
        "condition-else-branch",
    ],
)
def test_pool_repeat_refuses_reachable_meeting_modules(
    tmp_path: Path, entry_steps: list[list[str]], elements: list[list[str]] | None
) -> None:
    modules = [
        *entry_steps,
        ["Body", "Log", "ok", "", "", ""],
        ["Audit", "Wait For Devices", "sync", "5", "", ""],
    ]
    cases = [["FastCase", "Fast"]]
    with pytest.raises(SystemExit) as exc:
        _pool_project(tmp_path, cases, modules, elements=elements, include=["FastCase"])
    assert exc.value.code == 1


def test_needs_driver_ignores_unrelated_params_matching_ui_modules(tmp_path: Path) -> None:
    modules = [
        ["RunApi", "Evaluate", "${res}", "TapUi", "", ""],
        ["RunApi", "Invoke API", "my_api", "event_name=TapUi", "", ""],
        ["TapUi", "Press Element", "#btn", "", "", ""],
    ]
    cases = [["ApiCase", "RunApi"], ["UiCase", "TapUi"]]
    runner = _driverless_project(tmp_path, cases, modules, include=["ApiCase"])
    assert runner._needs_driver() is False


@pytest.mark.parametrize(
    ("entry_steps", "elements"),
    [
        ([["Wrap", "Execute Module", "module_name=TapUi", "", "", ""]], None),
        ([["Wrap", "Execute Module", "${ui_mod}", "", "", ""]], [["ui_mod", "TapUi"]]),
        ([["Wrap", "Execute Module", "${call}", "", "", ""]], [["call", "module_name=TapUi"]]),
        ([["Wrap", "Execute Module", "module_name=${ui_mod}", "", "", ""]], [["ui_mod", "Noop"], ["ui_mod", "TapUi"]]),
        ([["Wrap", "Run Loop", "TapUi", "2", "", ""]], None),
        ([["Wrap", "Condition", "!TapUi", "Noop", "", ""]], None),
    ],
    ids=[
        "execute-module-named",
        "execute-module-var",
        "execute-module-element-named-kwarg",
        "execute-module-named-element-fallback",
        "run-loop-target",
        "condition-module-check",
    ],
)
def test_needs_driver_follows_invoked_ui_modules(
    tmp_path: Path, entry_steps: list[list[str]], elements: list[list[str]] | None
) -> None:
    modules = [
        *entry_steps,
        ["Noop", "Log", "ok", "", "", ""],
        ["TapUi", "Press Element", "#btn", "", "", ""],
    ]
    cases = [["ApiCase", "Wrap"]]
    with pytest.raises(SystemExit) as exc:
        _driverless_project(tmp_path, cases, modules, elements=elements, include=["ApiCase"])
    assert exc.value.code == 1


def test_reachable_modules_handles_cycles_without_error(tmp_path: Path) -> None:
    modules = [
        ["LoopA", "Execute Module", "LoopB", "", "", ""],
        ["LoopB", "Execute Module", "LoopA", "", "", ""],
    ]
    runner = _driverless_project(tmp_path, [["CyclicCase", "LoopA"]], modules, include=["CyclicCase"])
    assert runner._needs_driver() is False
